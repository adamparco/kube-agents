"""Bounded-concurrency HTTP server for the P5 outcome and value ledger.

Serves ``GET /healthz``, ``GET /api/value``, ``GET /api/value/export.csv``,
``GET /api/value/export.md``, ``GET /api/runs/<id>/evidence``,
``GET /api/refinements``, and ``POST /api/runs`` with a fixed worker pool,
admission semaphore, bounded request body size, and optional bearer token auth
loaded from ``LEDGER_AUTH_TOKEN_ENV``.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import math
import os
import re
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import aggregator, evidence, refinement, schema
from .store import ACTION_INSERTED, OutcomeStore

LOGGER = logging.getLogger("agentic.ledger.server")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8710
DEFAULT_MAX_WORKERS = 8
MAX_ALLOWED_WORKERS = 64
DEFAULT_QUEUE_FACTOR = 2
DEFAULT_LISTEN_BACKLOG = 64
REQUEST_SOCKET_TIMEOUT_SECONDS = 15.0
MAX_REQUEST_BODY_BYTES = 1048576

# Name of the environment variable carrying an optional bearer token.
LEDGER_AUTH_TOKEN_ENV = "LEDGER_AUTH_TOKEN"
BEARER_PREFIX = "Bearer "
AUTHORIZATION_HEADER = "Authorization"
WWW_AUTHENTICATE_BEARER = "Bearer"

CONTENT_TYPE_JSON = "application/json; charset=utf-8"
CONTENT_TYPE_CSV = "text/csv; charset=utf-8"
CONTENT_TYPE_MARKDOWN = "text/markdown; charset=utf-8"
CSV_DISPOSITION = 'attachment; filename="value-summary.csv"'
CACHE_CONTROL_NO_STORE = "no-store"
NOSNIFF_VALUE = "nosniff"
OVERLOAD_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: application/json; charset=utf-8\r\n"
    b"Cache-Control: no-store\r\n"
    b"Content-Length: 29\r\n"
    b"Connection: close\r\n\r\n"
    b'{"error":"server_overloaded"}'
)

HEALTHZ_PATH = "/healthz"
VALUE_PATH = "/api/value"
VALUE_EXPORT_PATH = "/api/value/export"
VALUE_CSV_PATH = "/api/value/export.csv"
VALUE_MD_PATH = "/api/value/export.md"
VALUE_REFINEMENTS_PATH = "/api/value/refinements"
REFINEMENTS_PATH = "/api/refinements"
RUNS_PATH = "/api/runs"
EVIDENCE_PATH_RE = re.compile(r"^/api/(?:value/)?runs/([^/]+)/evidence\Z")

FORMAT_JSON = "json"
FORMAT_MD = "md"
FORMAT_CSV = "csv"
FORMAT_MARKDOWN = "markdown"
MAX_INT_PARAM_CHARS = 32
OVERLOAD_SOCKET_TIMEOUT_SECONDS = 1.0


def is_loopback_host(host: str) -> bool:
    """Return ``True`` only when ``host`` names a loopback address."""
    cleaned = str(host or "").strip().strip("[]").lower()
    if cleaned in {"localhost", "127.0.0.1", "::1"}:
        return True
    if not cleaned:
        return False
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _reject_json_constant(token: str) -> Any:
    raise schema.ValidationError(f"invalid JSON constant: {token}")


def _parse_int_param(
    query: dict[str, list[str]],
    name: str,
    default: int,
    *,
    min_value: int,
    max_value: int | None = None,
) -> int:
    values = query.get(name)
    if not values or not values[0].strip():
        return default
    raw = values[0].strip()
    if len(raw) > MAX_INT_PARAM_CHARS:
        raise schema.ValidationError(f"{name} is out of range")
    try:
        parsed = int(raw)
    except (ValueError, OverflowError) as exc:
        raise schema.ValidationError(f"{name} must be an integer") from exc
    if parsed < min_value or (max_value is not None and parsed > max_value):
        bound = f"[{min_value}, {max_value}]" if max_value is not None else f">= {min_value}"
        raise schema.ValidationError(f"{name} must be in {bound}")
    return parsed


def _parse_float_param(
    query: dict[str, list[str]],
    name: str,
    default: float,
    *,
    min_value: float,
    max_value: float | None = None,
) -> float:
    values = query.get(name)
    if not values or not values[0].strip():
        return default
    raw = values[0].strip()
    try:
        parsed = float(raw)
    except (ValueError, OverflowError) as exc:
        raise schema.ValidationError(f"{name} must be a number") from exc
    if not math.isfinite(parsed) or parsed < min_value or (max_value is not None and parsed > max_value):
        bound = f"[{min_value}, {max_value}]" if max_value is not None else f">= {min_value}"
        raise schema.ValidationError(f"{name} must be a finite number in {bound}")
    return parsed


class LedgerHTTPServer(ThreadingHTTPServer):
    """``ThreadingHTTPServer`` with a bounded worker pool and admission semaphore."""

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = DEFAULT_LISTEN_BACKLOG

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        store: OutcomeStore,
        host_monthly_usd: float = aggregator.DEFAULT_HOST_MONTHLY_USD,
        jsonl_path: str | Path | None = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
        max_body_bytes: int = MAX_REQUEST_BODY_BYTES,
        auth_token_env: str = LEDGER_AUTH_TOKEN_ENV,
        owns_store: bool = False,
    ) -> None:
        _, valid_host_cost = aggregator.validate_window_params(
            aggregator.DEFAULT_SUMMARY_DAYS, host_monthly_usd
        )
        host = str(server_address[0])
        self.auth_token_env = auth_token_env
        if not is_loopback_host(host) and not self.configured_bearer_token():
            raise schema.ValidationError(
                f"refusing unauthenticated non-loopback bind on {host!r}; "
                f"set {auth_token_env or LEDGER_AUTH_TOKEN_ENV} first"
            )
        bounded_workers = max(1, min(int(max_workers), MAX_ALLOWED_WORKERS))
        self.store = store
        self._owns_store = bool(owns_store)
        self.host_monthly_usd = valid_host_cost
        self.jsonl_path = Path(jsonl_path) if jsonl_path is not None else None
        self.max_workers = bounded_workers
        self.max_body_bytes = max(1, int(max_body_bytes))
        self._max_in_flight = bounded_workers * DEFAULT_QUEUE_FACTOR
        self._admission = threading.BoundedSemaphore(self._max_in_flight)
        self._executor = ThreadPoolExecutor(
            max_workers=bounded_workers,
            thread_name_prefix="ledger-http",
        )
        super().__init__(server_address, LedgerRequestHandler)

    def configured_bearer_token(self) -> str:
        """Read the configured bearer token from ``self.auth_token_env`` (never logged)."""
        if not self.auth_token_env:
            return ""
        return os.environ.get(self.auth_token_env, "").strip()

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._admission.acquire(blocking=False):
            try:
                request.settimeout(OVERLOAD_SOCKET_TIMEOUT_SECONDS)
                request.sendall(OVERLOAD_RESPONSE)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            self._executor.submit(self._handle_bounded, request, client_address)
        except RuntimeError:
            self._admission.release()
            self.shutdown_request(request)

    def _handle_bounded(self, request: Any, client_address: Any) -> None:
        try:
            request.settimeout(REQUEST_SOCKET_TIMEOUT_SECONDS)
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            self._admission.release()

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self._executor.shutdown(wait=True)
            if self._owns_store:
                self.store.close()


class LedgerRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the P5 ledger service."""

    server: LedgerHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        LOGGER.debug("request from %s: %s", self.address_string(), format % args)

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", CACHE_CONTROL_NO_STORE)
        self.send_header("X-Content-Type-Options", NOSNIFF_VALUE)
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: Any,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        encoded = json.dumps(
            payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        self._send_bytes(status, CONTENT_TYPE_JSON, encoded, extra_headers=extra_headers)

    def _send_error_json(self, status: int, code: str, detail: str) -> None:
        self._send_json(status, {"error": code, "detail": detail})

    def _authorize(self) -> bool:
        expected = self.server.configured_bearer_token()
        if not expected:
            return True
        header = self.headers.get(AUTHORIZATION_HEADER, "")
        if not header.startswith(BEARER_PREFIX):
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthorized", "detail": "Bearer token required."},
                extra_headers={"WWW-Authenticate": WWW_AUTHENTICATE_BEARER},
            )
            return False
        presented = header[len(BEARER_PREFIX) :].strip()
        if not hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8")):
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthorized", "detail": "Invalid bearer token."},
                extra_headers={"WWW-Authenticate": WWW_AUTHENTICATE_BEARER},
            )
            return False
        return True

    def _read_value_query(self, query: dict[str, list[str]]) -> tuple[int, float, str | None]:
        days = _parse_int_param(
            query,
            "days",
            aggregator.DEFAULT_SUMMARY_DAYS,
            min_value=schema.MIN_WINDOW_DAYS,
            max_value=schema.MAX_WINDOW_DAYS,
        )
        host_monthly = _parse_float_param(
            query,
            "host_monthly_usd",
            self.server.host_monthly_usd,
            min_value=0.0,
            max_value=schema.MAX_USD,
        )
        raw_pack = (query.get("pack") or [""])[0]
        pack = schema.validate_pack_filter(raw_pack)
        return days, host_monthly, pack

    def _send_export(self, fmt: str, days: int, host_monthly: float, pack: str | None) -> None:
        summary = aggregator.summarize_outcomes(
            self.server.store, days=days, host_monthly_usd=host_monthly, pack=pack
        )
        if fmt == FORMAT_CSV:
            csv_text = aggregator.format_csv(summary)
            self._send_bytes(
                HTTPStatus.OK,
                CONTENT_TYPE_CSV,
                csv_text.encode("utf-8"),
                extra_headers={
                    "Content-Disposition": f'attachment; filename="kube-agents-value-{days}d.csv"'
                },
            )
            return
        if fmt == FORMAT_MARKDOWN:
            md_text = aggregator.format_markdown(summary)
            self._send_bytes(
                HTTPStatus.OK,
                CONTENT_TYPE_MARKDOWN,
                md_text.encode("utf-8"),
                extra_headers={
                    "Content-Disposition": f'attachment; filename="kube-agents-value-{days}d.md"'
                },
            )
            return
        raise schema.ValidationError("format must be 'csv' or 'markdown'")

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler naming
        parsed = urllib.parse.urlsplit(self.path)
        raw_path = parsed.path
        if raw_path == HEALTHZ_PATH:
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            return
        if not self._authorize():
            return
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        try:
            if raw_path == VALUE_PATH:
                days, host_monthly, pack = self._read_value_query(query)
                summary = aggregator.summarize_outcomes(
                    self.server.store, days=days, host_monthly_usd=host_monthly, pack=pack
                )
                self._send_json(HTTPStatus.OK, summary)
                return
            if raw_path == VALUE_EXPORT_PATH:
                days, host_monthly, pack = self._read_value_query(query)
                fmt = (query.get("format") or [""])[0].strip().lower()
                self._send_export(fmt, days, host_monthly, pack)
                return
            if raw_path == VALUE_CSV_PATH:
                days, host_monthly, pack = self._read_value_query(query)
                self._send_export(FORMAT_CSV, days, host_monthly, pack)
                return
            if raw_path == VALUE_MD_PATH:
                days, host_monthly, pack = self._read_value_query(query)
                self._send_export(FORMAT_MARKDOWN, days, host_monthly, pack)
                return
            if raw_path in {REFINEMENTS_PATH, VALUE_REFINEMENTS_PATH}:
                days = _parse_int_param(
                    query,
                    "days",
                    refinement.DEFAULT_REFINEMENT_DAYS,
                    min_value=schema.MIN_WINDOW_DAYS,
                    max_value=schema.MAX_WINDOW_DAYS,
                )
                min_runs = _parse_int_param(
                    query,
                    "min_runs",
                    refinement.DEFAULT_MIN_RUNS,
                    min_value=1,
                    max_value=schema.MAX_SAFE_INT,
                )
                max_close = _parse_float_param(
                    query,
                    "max_close_rate",
                    refinement.DEFAULT_MAX_CLOSE_RATE,
                    min_value=refinement.MIN_RATE,
                    max_value=refinement.MAX_RATE,
                )
                max_edit = _parse_float_param(
                    query,
                    "max_edit_rate",
                    refinement.DEFAULT_MAX_EDIT_RATE,
                    min_value=refinement.MIN_RATE,
                    max_value=refinement.MAX_RATE,
                )
                max_error = _parse_float_param(
                    query,
                    "max_error_rate",
                    refinement.DEFAULT_MAX_ERROR_RATE,
                    min_value=refinement.MIN_RATE,
                    max_value=refinement.MAX_RATE,
                )
                fmt = (query.get("format") or [FORMAT_JSON])[0].strip().lower()
                if fmt not in {FORMAT_JSON, FORMAT_MD}:
                    raise schema.ValidationError("format must be 'json' or 'md'")
                report = refinement.detect_refinements(
                    self.server.store,
                    days=days,
                    min_runs=min_runs,
                    max_close_rate=max_close,
                    max_edit_rate=max_edit,
                    max_error_rate=max_error,
                )
                if fmt == FORMAT_MD:
                    self._send_bytes(
                        HTTPStatus.OK,
                        CONTENT_TYPE_MARKDOWN,
                        refinement.format_refinements_markdown(report).encode("utf-8"),
                    )
                else:
                    self._send_json(HTTPStatus.OK, report)
                return
            match = EVIDENCE_PATH_RE.match(raw_path)
            if match:
                run_id = urllib.parse.unquote(match.group(1))
                validated_id = schema.validate_run_id(run_id)
                fmt = (query.get("format") or [FORMAT_JSON])[0].strip().lower()
                if fmt not in {FORMAT_JSON, FORMAT_MD}:
                    raise schema.ValidationError("format must be 'json' or 'md'")
                record = self.server.store.get_run(validated_id)
                if record is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", "Run not found.")
                    return
                packet = evidence.build_evidence_packet(record)
                if fmt == FORMAT_MD:
                    self._send_bytes(
                        HTTPStatus.OK,
                        CONTENT_TYPE_MARKDOWN,
                        evidence.format_evidence_markdown(packet).encode("utf-8"),
                    )
                else:
                    self._send_json(HTTPStatus.OK, packet)
                return
        except (schema.ValidationError, ValueError, OverflowError) as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc))
            return
        except Exception:
            LOGGER.exception("Unhandled error handling GET %s", raw_path)
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error", "Internal server error.")
            return
        self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", "Endpoint not found.")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler naming
        parsed = urllib.parse.urlsplit(self.path)
        if not self._authorize():
            return
        if parsed.path != RUNS_PATH:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", "Endpoint not found.")
            return
        if self.headers.get("Transfer-Encoding"):
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "invalid_request", "Transfer-Encoding is not supported."
            )
            return
        all_lens = self.headers.get_all("Content-Length") or []
        if not all_lens:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "invalid_request", "Content-Length header is required."
            )
            return
        try:
            parsed_lens = {int(v.strip()) for v in all_lens}
        except ValueError:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "invalid_request", "Content-Length must be an integer."
            )
            return
        if len(parsed_lens) != 1:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "invalid_request", "Conflicting Content-Length headers."
            )
            return
        content_length = next(iter(parsed_lens))
        if content_length < 0:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "invalid_request", "Content-Length must be non-negative."
            )
            return
        if content_length > self.server.max_body_bytes:
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "payload_too_large",
                f"Request body exceeds {self.server.max_body_bytes} bytes.",
            )
            return
        body_bytes = self.rfile.read(content_length)
        if len(body_bytes) != content_length:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "invalid_request", "Incomplete request body."
            )
            return
        try:
            payload = json.loads(body_bytes.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, OverflowError, RecursionError) as exc:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "invalid_json", f"Body must be valid UTF-8 JSON: {exc}"
            )
            return
        try:
            result = self.server.store.record(payload, jsonl_path=self.server.jsonl_path)
        except (schema.ValidationError, ValueError, OverflowError) as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_outcome", str(exc))
            return
        except Exception:
            LOGGER.exception("Unhandled error handling POST %s", parsed.path)
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error", "Internal server error.")
            return
        status = HTTPStatus.CREATED if result["action"] == ACTION_INSERTED else HTTPStatus.OK
        self._send_json(status, {"run_id": result["run_id"], "action": result["action"]})


def create_server(
    db_path: str | Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    host_monthly_usd: float = aggregator.DEFAULT_HOST_MONTHLY_USD,
    jsonl_path: str | Path | None = None,
    max_workers: int = DEFAULT_MAX_WORKERS,
    max_body_bytes: int = MAX_REQUEST_BODY_BYTES,
    auth_token_env: str = LEDGER_AUTH_TOKEN_ENV,
) -> LedgerHTTPServer:
    """Create a configured ``LedgerHTTPServer`` bound to ``(host, port)``."""
    _, valid_host_cost = aggregator.validate_window_params(
        aggregator.DEFAULT_SUMMARY_DAYS, host_monthly_usd
    )
    if not is_loopback_host(host) and not os.environ.get(auth_token_env or "", "").strip():
        raise schema.ValidationError(
            f"refusing unauthenticated non-loopback bind on {host!r}; "
            f"set {auth_token_env or LEDGER_AUTH_TOKEN_ENV} first"
        )
    store = OutcomeStore(db_path)
    try:
        return LedgerHTTPServer(
            (host, int(port)),
            store=store,
            host_monthly_usd=valid_host_cost,
            jsonl_path=jsonl_path,
            max_workers=max_workers,
            max_body_bytes=max_body_bytes,
            auth_token_env=auth_token_env,
            owns_store=True,
        )
    except Exception:
        store.close()
        raise
