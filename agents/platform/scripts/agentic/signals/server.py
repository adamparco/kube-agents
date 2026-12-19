"""Signal ingestion processor and bounded-concurrency HTTP receiver."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from agentic.signals.adapters import (
    AdapterError,
    list_adapters,
    load_adapter,
    normalize_payload,
    select_snapshot_spec,
)
from agentic.signals.recorder import (
    JSON_FILE_SUFFIX,
    SnapshotError,
    capture_snapshot,
    list_snapshots,
)
from agentic.signals.routing import load_routing_config, resolve_owner
from agentic.signals.schema import (
    DECISION_DISPATCH,
    DECISION_RATE_LIMITED,
    DEFAULT_DELIVERY_MODE,
    DEFAULT_TRIGGER_PROFILE,
    EMIT_ENVELOPE_DECISIONS,
    build_trigger_envelope,
    is_dns_label,
)
from agentic.signals.storm import (
    DEFAULT_BUDGET_PER_HOUR,
    DEFAULT_DEDUP_WINDOW_SECONDS,
    DEFAULT_FOLD_WINDOW_SECONDS,
    DEFAULT_PLATFORM_NAMESPACES,
    DEFAULT_RESOLVED_WINDOW_SECONDS,
    StormConfig,
    StormController,
)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_MAX_WORKERS = 8
MAX_WORKERS_CEILING = 64
DEFAULT_MAX_QUEUED = 32
DEFAULT_REQUEST_QUEUE_SIZE = 64
DEFAULT_MAX_BODY_BYTES = 1_048_576
MAX_BODY_BYTES_CEILING = 16_777_216
DEFAULT_SOCKET_TIMEOUT_SECONDS = 15.0
DEFAULT_TIMESTAMP_SKEW_SECONDS = 300

PATH_HEALTHZ = "/healthz"
PATH_STATS = "/v1/signals/stats"
PATH_SIGNALS_PREFIX = "/v1/signals/"
CONTENT_TYPE_HEADER = "Content-Type"
CONTENT_LENGTH_HEADER = "Content-Length"
CONTENT_TYPE_JSON = "application/json"
RETRY_AFTER_HEADER = "Retry-After"
DEFAULT_AUTH_HEADER = "Authorization"
DEFAULT_BEARER_PREFIX = "Bearer "
DEFAULT_HMAC_HEADER = "X-Signature-256"
DEFAULT_HMAC_PREFIX = "sha256="
AUTH_MODE_NONE = "none"
AUTH_MODE_BEARER = "bearer"
AUTH_MODE_HMAC = "hmac-sha256"
AUTH_TOKEN_ENV_FIELD = "token_env"
HMAC_SIGNING_KEY_ENV_FIELD = "hmac_signing_key_env"
HMAC_MULTI_SEP = ","
DEFAULT_SIGNED_FORMAT = "{timestamp}.{body}"

OVERLOAD_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: application/json\r\n"
    b"Connection: close\r\n"
    b"Content-Length: 31\r\n"
    b"\r\n"
    b'{"error":"server overloaded"}\r\n'
)
GKE_CONTEXT_TEMPLATE = "gke_{project}_{location}_{cluster}"


class ServerConfigError(ValueError):
    """Raised when the HTTP receiver YAML config is invalid."""


@dataclass(frozen=True)
class SourceConfig:
    """Per-source receiver configuration."""

    name: str
    adapter: str
    auth: dict[str, Any] = field(default_factory=dict)
    fan_out_mode: str | None = None
    budget_per_hour: int | None = None
    platform_only: bool | None = None
    capture_live: bool | None = None
    profile: str | None = None
    delivery_mode: str | None = None
    kube_context: str = ""


@dataclass(frozen=True)
class ServerConfig:
    """Validated receiver configuration loaded from YAML."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    max_workers: int = DEFAULT_MAX_WORKERS
    max_queued: int = DEFAULT_MAX_QUEUED
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    socket_timeout_seconds: float = DEFAULT_SOCKET_TIMEOUT_SECONDS
    default_budget_per_hour: int = DEFAULT_BUDGET_PER_HOUR
    dedup_window_seconds: int = DEFAULT_DEDUP_WINDOW_SECONDS
    fold_window_seconds: int = DEFAULT_FOLD_WINDOW_SECONDS
    resolved_window_seconds: int = DEFAULT_RESOLVED_WINDOW_SECONDS
    platform_only: bool = False
    escalate_owned_critical: bool = False
    capture_live: bool = False
    snapshot_dir: str = ""
    repo_dir: str = ""
    kube_context: str = ""
    profile: str = DEFAULT_TRIGGER_PROFILE
    delivery_mode: str = DEFAULT_DELIVERY_MODE
    routing: dict[str, Any] = field(default_factory=dict)
    platform_namespaces: frozenset[str] = field(
        default_factory=lambda: DEFAULT_PLATFORM_NAMESPACES
    )
    platform_owners: frozenset[str] = field(default_factory=frozenset)
    adapters_dir: str = ""
    snapshots_dir: str = ""
    sources: dict[str, SourceConfig] = field(default_factory=dict)


def load_server_config(path: str | Path) -> ServerConfig:
    """Parse and validate a receiver config YAML file."""
    file_path = Path(path)
    try:
        raw = yaml.safe_load(file_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ServerConfigError(f"failed to load server config {path}: {exc}") from exc
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ServerConfigError("server config must be a YAML mapping")

    max_workers = int(raw.get("max_workers", DEFAULT_MAX_WORKERS))
    if max_workers < 1 or max_workers > MAX_WORKERS_CEILING:
        raise ServerConfigError(
            f"max_workers must be between 1 and {MAX_WORKERS_CEILING}"
        )
    max_queued = int(raw.get("max_queued", DEFAULT_MAX_QUEUED))
    if max_queued < 0:
        raise ServerConfigError("max_queued must be non-negative")
    max_body_bytes = int(raw.get("max_body_bytes", DEFAULT_MAX_BODY_BYTES))
    if max_body_bytes < 1 or max_body_bytes > MAX_BODY_BYTES_CEILING:
        raise ServerConfigError(
            f"max_body_bytes must be between 1 and {MAX_BODY_BYTES_CEILING}"
        )
    default_budget = int(raw.get("default_budget_per_hour", DEFAULT_BUDGET_PER_HOUR))
    if default_budget < 0:
        raise ServerConfigError("default_budget_per_hour must be non-negative")

    raw_sources = raw.get("sources") or {}
    if not isinstance(raw_sources, dict):
        raise ServerConfigError("sources must be a mapping")
    sources: dict[str, SourceConfig] = {}
    for source_name, entry in raw_sources.items():
        name = str(source_name).strip()
        if not is_dns_label(name):
            raise ServerConfigError(f"source name {name!r} is not a DNS-1123 label")
        if isinstance(entry, str):
            entry = {"adapter": entry}
        if not isinstance(entry, dict):
            raise ServerConfigError(f"source {name!r} config must be a mapping")
        adapter_name = str(entry.get("adapter", "")).strip()
        if not adapter_name:
            raise ServerConfigError(f"source {name!r} is missing adapter")
        auth_cfg = entry.get("auth") or {"mode": AUTH_MODE_NONE}
        if not isinstance(auth_cfg, dict):
            raise ServerConfigError(f"source {name!r} auth must be a mapping")
        src_budget = entry.get("budget_per_hour")
        if src_budget is not None and int(src_budget) < 0:
            raise ServerConfigError(f"source {name!r} budget_per_hour must be non-negative")
        sources[name] = SourceConfig(
            name=name,
            adapter=adapter_name,
            auth=dict(auth_cfg),
            fan_out_mode=str(entry["fan_out_mode"]) if entry.get("fan_out_mode") else None,
            budget_per_hour=int(src_budget) if src_budget is not None else None,
            platform_only=(
                bool(entry["platform_only"]) if "platform_only" in entry else None
            ),
            capture_live=bool(entry["capture_live"]) if "capture_live" in entry else None,
            profile=str(entry["profile"]) if entry.get("profile") else None,
            delivery_mode=(
                str(entry["delivery_mode"]) if entry.get("delivery_mode") else None
            ),
            kube_context=str(entry.get("kube_context", "")).strip(),
        )

    routing_cfg = raw.get("routing") or {}
    if isinstance(routing_cfg, str):
        routing_cfg = load_routing_config(routing_cfg)
    elif not isinstance(routing_cfg, dict):
        raise ServerConfigError("routing must be a mapping or file path")

    extra_ns = raw.get("platform_namespaces")
    platform_ns = (
        frozenset(str(ns) for ns in extra_ns)
        if isinstance(extra_ns, list)
        else DEFAULT_PLATFORM_NAMESPACES
    )
    raw_owners = raw.get("platform_owners") or []
    platform_owners = (
        frozenset(str(owner) for owner in raw_owners)
        if isinstance(raw_owners, list)
        else frozenset()
    )

    return ServerConfig(
        host=str(raw.get("host", DEFAULT_HOST)),
        port=int(raw.get("port", DEFAULT_PORT)),
        max_workers=max_workers,
        max_queued=max_queued,
        max_body_bytes=max_body_bytes,
        socket_timeout_seconds=float(
            raw.get("socket_timeout_seconds", DEFAULT_SOCKET_TIMEOUT_SECONDS)
        ),
        default_budget_per_hour=default_budget,
        dedup_window_seconds=int(
            raw.get("dedup_window_seconds", DEFAULT_DEDUP_WINDOW_SECONDS)
        ),
        fold_window_seconds=int(
            raw.get("fold_window_seconds", DEFAULT_FOLD_WINDOW_SECONDS)
        ),
        resolved_window_seconds=int(
            raw.get("resolved_window_seconds", DEFAULT_RESOLVED_WINDOW_SECONDS)
        ),
        platform_only=bool(raw.get("platform_only", False)),
        escalate_owned_critical=bool(raw.get("escalate_owned_critical", False)),
        capture_live=bool(raw.get("capture_live", False)),
        snapshot_dir=str(raw.get("snapshot_dir", "")),
        repo_dir=str(raw.get("repo_dir", "")),
        kube_context=str(raw.get("kube_context", "")),
        profile=str(raw.get("profile", DEFAULT_TRIGGER_PROFILE)),
        delivery_mode=str(raw.get("delivery_mode", DEFAULT_DELIVERY_MODE)),
        routing=routing_cfg,
        platform_namespaces=platform_ns,
        platform_owners=platform_owners,
        adapters_dir=str(raw.get("adapters_dir", "")),
        snapshots_dir=str(raw.get("snapshots_dir", "")),
        sources=sources,
    )


def _lookup_header(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    if hasattr(headers, "get"):
        direct = headers.get(name)
        if direct is not None:
            return str(direct)
        target_lower = name.lower()
        for key, value in headers.items():
            if str(key).lower() == target_lower:
                return str(value)
    return ""


def verify_request_auth(
    auth_cfg: dict[str, Any],
    headers: Any,
    raw_body: bytes,
    *,
    now: float | None = None,
) -> tuple[bool, int, str]:
    """Verify bearer token or HMAC-SHA256 signature from env-referenced credentials."""
    mode = str(auth_cfg.get("mode", AUTH_MODE_NONE)).strip().lower()
    if mode == AUTH_MODE_NONE:
        return True, HTTPStatus.OK, ""

    if mode == AUTH_MODE_BEARER:
        env_name = str(auth_cfg.get(AUTH_TOKEN_ENV_FIELD, "")).strip()
        if not env_name:
            return False, HTTPStatus.FORBIDDEN, "bearer auth env var not configured"
        expected_secret = os.environ.get(env_name, "")
        if not expected_secret:
            return False, HTTPStatus.FORBIDDEN, "bearer auth env var is empty"
        header_name = str(auth_cfg.get("header", DEFAULT_AUTH_HEADER))
        prefix = str(auth_cfg.get("prefix", DEFAULT_BEARER_PREFIX))
        provided_header = _lookup_header(headers, header_name).strip()
        if not provided_header:
            return False, HTTPStatus.UNAUTHORIZED, "missing authorization header"
        if prefix and not provided_header.startswith(prefix):
            return False, HTTPStatus.UNAUTHORIZED, "invalid authorization scheme"
        provided_token = provided_header[len(prefix) :].strip() if prefix else provided_header
        if not hmac.compare_digest(
            provided_token.encode("utf-8"), expected_secret.encode("utf-8")
        ):
            return False, HTTPStatus.UNAUTHORIZED, "invalid bearer token"
        return True, HTTPStatus.OK, ""

    if mode == AUTH_MODE_HMAC:
        env_name = str(auth_cfg.get(HMAC_SIGNING_KEY_ENV_FIELD, "")).strip()
        if not env_name:
            return False, HTTPStatus.FORBIDDEN, "hmac signing key env var not configured"
        hmac_secret = os.environ.get(env_name, "")
        if not hmac_secret:
            return False, HTTPStatus.FORBIDDEN, "hmac signing key env var is empty"
        header_name = str(auth_cfg.get("header", DEFAULT_HMAC_HEADER))
        prefix = str(auth_cfg.get("prefix", DEFAULT_HMAC_PREFIX))
        provided_header = _lookup_header(headers, header_name).strip()
        if not provided_header:
            return False, HTTPStatus.UNAUTHORIZED, "missing signature header"

        signed_bytes = raw_body
        ts_header = str(auth_cfg.get("timestamp_header", "")).strip()
        if ts_header:
            ts_raw = _lookup_header(headers, ts_header).strip()
            if not ts_raw:
                return False, HTTPStatus.UNAUTHORIZED, "missing signature timestamp header"
            try:
                ts_val = float(ts_raw)
            except ValueError:
                return False, HTTPStatus.UNAUTHORIZED, "invalid signature timestamp"
            current = time.time() if now is None else float(now)
            max_skew = float(auth_cfg.get("max_skew_seconds", DEFAULT_TIMESTAMP_SKEW_SECONDS))
            if abs(current - ts_val) > max_skew:
                return False, HTTPStatus.UNAUTHORIZED, "signature timestamp outside allowed skew"
            signed_format = str(auth_cfg.get("signed_format", DEFAULT_SIGNED_FORMAT))
            signed_bytes = signed_format.format(
                timestamp=ts_raw, body=raw_body.decode("utf-8", errors="replace")
            ).encode("utf-8")

        expected_digest = hmac.new(
            hmac_secret.encode("utf-8"), signed_bytes, hashlib.sha256
        ).hexdigest()
        candidates = [part.strip() for part in provided_header.split(HMAC_MULTI_SEP) if part.strip()]
        for candidate in candidates:
            if prefix:
                if not candidate.startswith(prefix):
                    continue
                digest_part = candidate[len(prefix) :].strip().lower()
            else:
                digest_part = candidate.strip().lower()
            if hmac.compare_digest(digest_part, expected_digest):
                return True, HTTPStatus.OK, ""
        return False, HTTPStatus.UNAUTHORIZED, "invalid signature"

    return False, HTTPStatus.FORBIDDEN, f"unsupported auth mode: {mode!r}"


def _derive_context(signal: dict[str, Any], explicit_context: str) -> str:
    if explicit_context:
        return explicit_context
    target = signal.get("target", {})
    project = str(target.get("project", "")).strip()
    location = str(target.get("location", "")).strip()
    cluster = str(target.get("cluster", "")).strip()
    if project and location and cluster:
        return GKE_CONTEXT_TEMPLATE.format(
            project=project, location=location, cluster=cluster
        )
    return ""


class SignalProcessor:
    """Shared pipeline: adapt -> route owner -> storm control -> snapshot -> A2A envelope."""

    def __init__(
        self,
        storm: StormController,
        *,
        repo_dir: str | Path | None = None,
        routing_config: dict[str, Any] | None = None,
        snapshot_dir: str | Path | None = None,
        adapters_dirs: list[Path] | None = None,
        snapshots_dirs: list[Path] | None = None,
        default_profile: str = DEFAULT_TRIGGER_PROFILE,
        default_delivery_mode: str = DEFAULT_DELIVERY_MODE,
        default_context: str = "",
        snapshot_runner: Any = None,
    ) -> None:
        self.storm = storm
        self.repo_dir = Path(repo_dir) if repo_dir else None
        self.routing_config = routing_config or {}
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir else None
        self.adapters_dirs = adapters_dirs or []
        self.snapshots_dirs = snapshots_dirs or []
        self.default_profile = default_profile
        self.default_delivery_mode = default_delivery_mode
        self.default_context = default_context
        self.snapshot_runner = snapshot_runner

    def process_payload(
        self,
        *,
        adapter_name: str,
        source: str,
        payload: Any,
        capture_live: bool = False,
        budget_per_hour: int | None = None,
        platform_only: bool | None = None,
        fan_out_mode: str | None = None,
        context: str = "",
        profile: str | None = None,
        delivery_mode: str | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Normalize and process a raw payload, returning one result dict per signal."""
        adapter = load_adapter(adapter_name, extra_dirs=self.adapters_dirs)
        signals = normalize_payload(
            adapter,
            payload,
            source=source,
            fan_out_mode=fan_out_mode,
            extra_dirs=self.adapters_dirs,
        )
        results: list[dict[str, Any]] = []
        for signal in signals:
            signal["owner"] = resolve_owner(
                signal, repo_dir=self.repo_dir, routing_config=self.routing_config
            )
            decision = self.storm.evaluate(
                signal,
                now=now,
                budget_per_hour=budget_per_hour,
                platform_only=platform_only,
            )
            snapshot: dict[str, Any] | None = None
            if capture_live and decision.decision == DECISION_DISPATCH:
                spec_adapter = adapter
                if signal["adapter"] != adapter.get("name"):
                    try:
                        spec_adapter = load_adapter(
                            signal["adapter"], extra_dirs=self.adapters_dirs
                        )
                    except AdapterError:
                        spec_adapter = adapter
                spec_name = select_snapshot_spec(spec_adapter, signal)
                resolved_ctx = _derive_context(signal, context or self.default_context)
                try:
                    snapshot = capture_snapshot(
                        spec_name,
                        signal["target"],
                        signal_id=signal["signal_id"],
                        context=resolved_ctx,
                        snapshot_dir=self.snapshot_dir,
                        extra_dirs=self.snapshots_dirs,
                        runner=self.snapshot_runner,
                    )
                    if self.snapshot_dir is not None:
                        signal["snapshot_ref"] = str(
                            self.snapshot_dir
                            / f"{snapshot['snapshot_id']}{JSON_FILE_SUFFIX}"
                        )
                    else:
                        signal["snapshot_ref"] = snapshot["snapshot_id"]
                except SnapshotError:
                    snapshot = None

            trigger_envelope: dict[str, Any] | None = None
            if decision.decision in EMIT_ENVELOPE_DECISIONS:
                trigger_envelope = build_trigger_envelope(
                    signal,
                    snapshot,
                    profile=profile or self.default_profile,
                    delivery_mode=delivery_mode or self.default_delivery_mode,
                    decision=decision.decision,
                )
            entry: dict[str, Any] = {
                "decision": decision.decision,
                "reason": decision.reason,
                "signal": signal,
                "snapshot": snapshot,
                "trigger_envelope": trigger_envelope,
            }
            if decision.parent_episode_key:
                entry["parent_episode_key"] = decision.parent_episode_key
            if decision.retry_after_seconds:
                entry["retry_after_seconds"] = decision.retry_after_seconds
            results.append(entry)
        return results


def format_ingest_response(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Format one or many ingestion results into the contract JSON envelope."""
    if not results:
        return {
            "decision": "filtered",
            "reason": "no signals produced by payload",
            "signal": None,
            "snapshot": None,
            "trigger_envelope": None,
            "count": 0,
            "results": [],
        }
    if len(results) == 1:
        return results[0]
    first = results[0]
    return {
        "decision": first["decision"],
        "reason": first.get("reason", ""),
        "count": len(results),
        "signal": first["signal"],
        "snapshot": first["snapshot"],
        "trigger_envelope": first["trigger_envelope"],
        "results": results,
    }


class SignalRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the bounded signal receiver."""

    def log_message(self, format: str, *args: Any) -> None:
        message = format % args
        sys.stderr.write(f"signals-server: {self.address_string()} {message}\n")

    def _send_json(
        self,
        status: int,
        body: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header(CONTENT_TYPE_HEADER, CONTENT_TYPE_JSON)
        self.send_header(CONTENT_LENGTH_HEADER, str(len(encoded)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:
        server: BoundedThreadingHTTPServer = self.server  # type: ignore[assignment]
        path = urlsplit(self.path).path
        if path == PATH_HEALTHZ:
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "adapters": len(server.adapter_names),
                    "snapshots": len(server.snapshot_names),
                    "sources": sorted(server.config.sources),
                },
            )
            return
        if path == PATH_STATS:
            self._send_json(HTTPStatus.OK, server.processor.storm.stats())
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        server: BoundedThreadingHTTPServer = self.server  # type: ignore[assignment]
        path = urlsplit(self.path).path
        if not path.startswith(PATH_SIGNALS_PREFIX):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        source_name = path[len(PATH_SIGNALS_PREFIX) :]
        if not is_dns_label(source_name):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid source name"})
            return
        source_cfg = server.config.sources.get(source_name)
        if source_cfg is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown source"})
            return

        max_bytes = server.config.max_body_bytes
        raw_len = self.headers.get(CONTENT_LENGTH_HEADER)
        if raw_len is not None:
            try:
                content_len = int(raw_len)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid content-length"})
                return
            if content_len < 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid content-length"})
                return
            if content_len > max_bytes:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": f"body exceeds max_body_bytes ({max_bytes})"},
                )
                return
            raw_body = self.rfile.read(content_len)
        else:
            raw_body = self.rfile.read(max_bytes + 1)
            if len(raw_body) > max_bytes:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": f"body exceeds max_body_bytes ({max_bytes})"},
                )
                return

        ok, auth_status, auth_err = verify_request_auth(
            source_cfg.auth, self.headers, raw_body
        )
        if not ok:
            self._send_json(auth_status, {"error": auth_err})
            return

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid json payload"})
            return
        if not isinstance(payload, (dict, list)):
            self._send_json(
                HTTPStatus.BAD_REQUEST, {"error": "payload must be a JSON object or array"}
            )
            return

        try:
            results = server.processor.process_payload(
                adapter_name=source_cfg.adapter,
                source=source_cfg.name,
                payload=payload,
                capture_live=(
                    server.config.capture_live
                    if source_cfg.capture_live is None
                    else source_cfg.capture_live
                ),
                budget_per_hour=source_cfg.budget_per_hour,
                platform_only=source_cfg.platform_only,
                fan_out_mode=source_cfg.fan_out_mode,
                context=source_cfg.kube_context,
                profile=source_cfg.profile,
                delivery_mode=source_cfg.delivery_mode,
            )
        except AdapterError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        body = format_ingest_response(results)
        if results and all(entry["decision"] == DECISION_RATE_LIMITED for entry in results):
            retry_after = max(
                int(entry.get("retry_after_seconds", 1)) for entry in results
            )
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                body,
                extra_headers={RETRY_AFTER_HEADER: str(retry_after)},
            )
            return
        self._send_json(HTTPStatus.OK, body)


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bounded by a fixed worker pool and in-flight semaphore."""

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = DEFAULT_REQUEST_QUEUE_SIZE

    def __init__(
        self,
        server_address: tuple[str, int],
        config: ServerConfig,
        processor: SignalProcessor,
    ) -> None:
        self.config = config
        self.processor = processor
        self.adapter_names = [
            entry["name"] for entry in list_adapters(processor.adapters_dirs)
        ]
        self.snapshot_names = [
            entry["name"] for entry in list_snapshots(processor.snapshots_dirs)
        ]
        self._inflight_semaphore = threading.BoundedSemaphore(
            config.max_workers + config.max_queued
        )
        self._executor = ThreadPoolExecutor(
            max_workers=config.max_workers, thread_name_prefix="signals-http"
        )
        super().__init__(server_address, SignalRequestHandler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._inflight_semaphore.acquire(blocking=False):
            try:
                request.sendall(OVERLOAD_RESPONSE)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            self._executor.submit(self._run_worker, request, client_address)
        except RuntimeError:
            self._inflight_semaphore.release()
            self.shutdown_request(request)

    def _run_worker(self, request: Any, client_address: Any) -> None:
        try:
            request.settimeout(self.config.socket_timeout_seconds)
            self.finish_request(request, client_address)
        except Exception:  # noqa: BLE001 - mirrors socketserver.ThreadingMixIn.process_request_thread
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            self._inflight_semaphore.release()

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self._executor.shutdown(wait=True)
            self.processor.storm.close()


def create_server(
    config: ServerConfig,
    *,
    state_dir: str | Path | None = None,
    host: str | None = None,
    port: int | None = None,
    snapshot_runner: Any = None,
) -> BoundedThreadingHTTPServer:
    """Build a ready-to-serve BoundedThreadingHTTPServer from ServerConfig."""
    bind_host = config.host if host is None else host
    bind_port = config.port if port is None else port
    adapters_dirs = [Path(config.adapters_dir)] if config.adapters_dir else []
    snapshots_dirs = [Path(config.snapshots_dir)] if config.snapshots_dir else []
    for src in config.sources.values():
        load_adapter(src.adapter, extra_dirs=adapters_dirs)
    storm_cfg = StormConfig(
        dedup_window_seconds=config.dedup_window_seconds,
        fold_window_seconds=config.fold_window_seconds,
        resolved_window_seconds=config.resolved_window_seconds,
        budget_per_hour=config.default_budget_per_hour,
        platform_only=config.platform_only,
        escalate_owned_critical=config.escalate_owned_critical,
        platform_namespaces=config.platform_namespaces,
        platform_owners=config.platform_owners,
    )
    storm = StormController(state_dir=state_dir, config=storm_cfg)
    processor = SignalProcessor(
        storm,
        repo_dir=config.repo_dir or None,
        routing_config=config.routing,
        snapshot_dir=config.snapshot_dir or None,
        adapters_dirs=adapters_dirs,
        snapshots_dirs=snapshots_dirs,
        default_profile=config.profile,
        default_delivery_mode=config.delivery_mode,
        default_context=config.kube_context,
        snapshot_runner=snapshot_runner,
    )
    return BoundedThreadingHTTPServer((bind_host, bind_port), config, processor)
