"""Bounded-concurrency HTTP server for the P5 outcome and value ledger.

Serves ``GET /healthz``, ``GET /api/value``, ``GET /api/value/export.csv``,
``GET /api/value/export.md``, ``GET /api/runs/<id>/evidence``,
``GET /api/refinements``, and ``POST /api/runs`` with a fixed worker pool,
admission semaphore, bounded request body size, and optional bearer token auth
loaded from ``LEDGER_AUTH_TOKEN_ENV``.
"""

from __future__ import annotations

import hmac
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
VALUE_CSV_PATH = "/api/value/export.csv"
VALUE_MD_PATH = "/api/value/export.md"
REFINEMENTS_PATH = "/api/refinements"
RUNS_PATH = "/api/runs"
EVIDENCE_PATH_RE = re.compile(r"^/api/runs/([^/]+)/evidence$")

FORMAT_JSON = "json"
FORMAT_MD = "md"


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
    try:
        parsed = int(raw)
    except ValueError as exc:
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
    except ValueError as exc:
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
        bounded_workers = max(1, min(int(max_workers), MAX_ALLOWED_WORKERS))
        self.store = store
        self._owns_store = bool(owns_store)
        self.host_monthly_usd = float(host_monthly_usd)
        self.jsonl_path = Path(jsonl_path) if jsonl_path is not None else None
        self.max_workers = bounded_workers
        self.max_body_bytes = max(1, int(max_body_bytes))
        self.auth_token_env = auth_token_env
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
        encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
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

    def _read_value_query(self, query: dict[str, list[str]]) -> tuple[int, float]:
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
        )
        return days, host_monthly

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
                days, host_monthly = self._read_value_query(query)
                summary = aggregator.summarize_outcomes(
                    self.server.store, days=days, host_monthly_usd=host_monthly
                )
                self._send_json(HTTPStatus.OK, summary)
                return
            if raw_path == VALUE_CSV_PATH:
                days, host_monthly = self._read_value_query(query)
                summary = aggregator.summarize_outcomes(
                    self.server.store, days=days, host_monthly_usd=host_monthly
                )
                csv_text = aggregator.format_csv(summary)
                self._send_bytes(
                    HTTPStatus.OK,
                    CONTENT_TYPE_CSV,
                    csv_text.encode("utf-8"),
                    extra_headers={"Content-Disposition": CSV_DISPOSITION},
                )
                return
            if raw_path == VALUE_MD_PATH:
                days, host_monthly = self._read_value_query(query)
                summary = aggregator.summarize_outcomes(
                    self.server.store, days=days, host_monthly_usd=host_monthly
                )
                md_text = aggregator.format_markdown(summary)
                self._send_bytes(HTTPStatus.OK, CONTENT_TYPE_MARKDOWN, md_text.encode("utf-8"))
                return
            if raw_path == REFINEMENTS_PATH:
                days = _parse_int_param(
                    query,
                    "days",
                    refinement.DEFAULT_REFINEMENT_DAYS,
                    min_value=schema.MIN_WINDOW_DAYS,
                    max_value=schema.MAX_WINDOW_DAYS,
                )
                min_runs = _parse_int_param(
                    query, "min_runs", refinement.DEFAULT_MIN_RUNS, min_value=1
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
        except schema.ValidationError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc))
            return
        self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", "Endpoint not found.")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler naming
        parsed = urllib.parse.urlsplit(self.path)
        if not self._authorize():
            return
        if parsed.path != RUNS_PATH:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", "Endpoint not found.")
            return
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "invalid_request", "Content-Length header is required."
            )
            return
        try:
            content_length = int(raw_len.strip())
        except ValueError:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "invalid_request", "Content-Length must be an integer."
            )
            return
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
            payload = json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_error_json(
                HTTPStatus.BAD_REQUEST, "invalid_json", f"Body must be valid UTF-8 JSON: {exc}"
            )
            return
        try:
            result = self.server.store.record(payload, jsonl_path=self.server.jsonl_path)
        except schema.ValidationError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_outcome", str(exc))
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
    store = OutcomeStore(db_path)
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
