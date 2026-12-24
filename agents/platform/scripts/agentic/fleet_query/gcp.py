"""Strictly read-only Google Cloud REST wrapper with allowlist and auth-mode enforcement."""

from __future__ import annotations

import copy
import inspect
import json
import math
import os
import random
import re
import sys
import threading
import time
import weakref
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote_plus, urlencode, urlsplit

import api_policy
import credential_proxy_client

from . import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    EXIT_OK,
    FLEET_QUERY_SCHEMA,
    MILLISECONDS_PER_SECOND,
    UTF8_ENCODING,
    CommandReceipt,
    FleetQueryError,
    InvalidQueryError,
    PolicyRefusedError,
    truncate_text,
    utc_now_iso,
)
from ..receipts import receipt_bundle
from .cache import DEFAULT_CACHE_TTL_SECONDS, FileTTLCache
from .discovery import CommandRunner, GCLOUD_BIN, run_subprocess

AUTH_MODE_AUTO = "auto"
AUTH_MODE_BROKER = "broker"
AUTH_MODE_ADC = "adc"
SUPPORTED_AUTH_MODES = (AUTH_MODE_AUTO, AUTH_MODE_BROKER, AUTH_MODE_ADC)

METHOD_GET = api_policy.API_READ_METHOD
METHOD_POST = api_policy.API_BODY_METHOD
ALLOWED_METHODS = frozenset({METHOD_GET, METHOD_POST})
ALLOWED_POST_RULES = frozenset({api_policy.LOGGING_ENTRIES_LIST_RULE})

HTTPS_SCHEME = "https"
SCHEME_MARKER = "://"
BROKER_URL_ENV = credential_proxy_client.BROKER_URL_ENV
BROKER_EXEC_URL_ENV = credential_proxy_client.EXEC_URL_ENV
GCLOUD_ADC_TOKEN_ARGS = (GCLOUD_BIN, "auth", "application-default", "print-access-token")
ACCEPT_HEADER = "Accept"
ACCEPT_JSON = "application/json"
AUTHORIZATION_HEADER = "Authorization"
BEARER_PREFIX = "Bearer "
USER_PROJECT_HEADER = "x-goog-user-project"
PROJECT_PATTERN = re.compile(rf"^{api_policy.PROJECT}\Z")
FIELDS_QUERY_KEY = "fields="
FIELDS_QUERY_NAME = "fields"
# Mirror credential_proxy.API_RELAY_STRIPPED_QUERY_KEYS / FIELDS_QUERY_KEYS without
# importing credential_proxy (forbidden for sandbox-shipped modules).
CREDENTIAL_QUERY_KEYS = frozenset({
    "key",
    "access_token",
    "oauth_token",
    "bearer_token",
    "$key",
    "$access_token",
    "$oauth_token",
    "$bearer_token",
})
FIELDS_QUERY_KEYS = frozenset({FIELDS_QUERY_NAME, f"${FIELDS_QUERY_NAME}"})
QUERY_PAIR_SEP = "&"
QUERY_PIECE_SEP = ";"
QUERY_KEY_BOM = "\ufeff"
DOT_SEGMENT = ".."
STDIN_SENTINEL = "-"
CACHE_NAMESPACE_GCP = "gcp"
MAX_BODY_BYTES = 1_048_576
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_PROJECTS_FILE_BYTES = 4 * 1024 * 1024
HTTP_CHUNK_BYTES = 65_536
DEFAULT_MAX_PAGES = 10
DEFAULT_GCP_MAX_WORKERS = 8
MAX_GCP_MAX_WORKERS = 32
DEFAULT_MAX_RETRIES = 2
RETRY_BACKOFF_SECONDS = (0.5, 1.5)
MAX_RETRY_AFTER_SECONDS = 10.0
RETRYABLE_STATUS_CODES = frozenset({
    int(HTTPStatus.TOO_MANY_REQUESTS),
    int(HTTPStatus.SERVICE_UNAVAILABLE),
})
ADC_TOKEN_TTL_SECONDS = 45.0 * 60.0
ADC_TOKEN_CACHE_MAX_ENTRIES = 32
PROJECT_PLACEHOLDER = "{project}"
PAGE_TOKEN_KEY = "pageToken"
NEXT_PAGE_TOKEN_KEY = "nextPageToken"
PREFERRED_LIST_KEYS = (
    "items",
    "clusters",
    "entries",
    "services",
    "skus",
    "backupPlans",
    "backups",
    "restorePlans",
    "restores",
    "sinks",
    "commitments",
    "occurrences",
    "nodePools",
    "results",
)
NON_ITEM_LIST_KEYS = frozenset({"unreachable", "missingZones", "warnings"})
RULE_AUTH_REQUIRED = "gcp.auth.required"
RULE_POST_DISALLOWED = "gcp.api.post-disallowed"
BROKER_POLICY_BLOCKED_CODE = "SECURITY_POLICY_BLOCKED"
HTTP_OK_MIN = int(HTTPStatus.OK)
HTTP_OK_MAX = int(HTTPStatus.MULTIPLE_CHOICES)
ASCII_CONTROL_LIMIT = 32
FIELDS_SAFE_CHARS = ",/()"

_ADC_TOKEN_LOCK = threading.Lock()
_ADC_TOKEN_CACHE: list[tuple[Any, str, float]] = []


def _parse_gcp_path(raw_path: str) -> tuple[str, str, str]:
    cleaned = raw_path.strip()
    if not cleaned:
        raise InvalidQueryError("--path must be non-empty")
    if SCHEME_MARKER in cleaned:
        raise InvalidQueryError("--path must omit the scheme (expected <host>/<path>)")
    if any(ch.isspace() or ord(ch) < ASCII_CONTROL_LIMIT for ch in cleaned):
        raise InvalidQueryError("--path must not contain whitespace or control characters")
    if cleaned.startswith("/"):
        raise InvalidQueryError("--path must not start with '/' (expected <host>/<path>)")
    host_and_path, _, query = cleaned.partition("?")
    if "#" in host_and_path or "#" in query:
        raise InvalidQueryError("--path must not contain a URL fragment")
    host, sep, rel_path = host_and_path.partition("/")
    host = host.lower()
    if not sep or not host or not rel_path:
        raise InvalidQueryError("--path must be formatted as <host>/<path>")
    if not api_policy.HOST_SHAPE.fullmatch(host):
        raise InvalidQueryError(f"Invalid GCP API host {host!r}")
    if any(seg in ("", DOT_SEGMENT) for seg in rel_path.split("/")):
        raise PolicyRefusedError(
            "Path contains empty or traversal segments.",
            rule_id=api_policy.RULE_PATH,
        )
    return host, rel_path, query


def _load_body(body_file: str | None) -> Any:
    if not body_file:
        raise InvalidQueryError("POST requires --body-file with a JSON object")
    path = Path(body_file)
    if not path.is_file():
        raise InvalidQueryError(f"Body file not found: {body_file}")
    raw = path.read_bytes()
    if len(raw) > MAX_BODY_BYTES:
        raise InvalidQueryError(f"Body file exceeds {MAX_BODY_BYTES} bytes")
    try:
        return json.loads(raw.decode(UTF8_ENCODING))
    except (ValueError, UnicodeDecodeError) as exc:
        raise InvalidQueryError(f"Invalid JSON in --body-file: {exc}") from exc


def _broker_configured(environ: Mapping[str, str]) -> bool:
    return bool(environ.get(BROKER_URL_ENV, "").strip() or environ.get(BROKER_EXEC_URL_ENV, "").strip())


def _resolve_auth_mode(auth_mode: str, environ: Mapping[str, str]) -> str:
    mode = auth_mode.strip().lower()
    if mode not in SUPPORTED_AUTH_MODES:
        raise InvalidQueryError(f"Unsupported --auth-mode {auth_mode!r}; expected one of {SUPPORTED_AUTH_MODES}")
    if mode == AUTH_MODE_AUTO:
        if _broker_configured(environ):
            return AUTH_MODE_BROKER
        raise PolicyRefusedError(
            f"{BROKER_URL_ENV} is not set; refusing unauthenticated GCP call without explicit --auth-mode {AUTH_MODE_ADC}.",
            rule_id=RULE_AUTH_REQUIRED,
        )
    if mode == AUTH_MODE_BROKER and not _broker_configured(environ):
        raise PolicyRefusedError(
            f"{BROKER_URL_ENV} is not set for --auth-mode {AUTH_MODE_BROKER}.",
            rule_id=RULE_AUTH_REQUIRED,
        )
    return mode


def _make_weak_ref(obj: Any) -> Any | None:
    try:
        if inspect.ismethod(obj):
            return weakref.WeakMethod(obj)
        return weakref.ref(obj)
    except TypeError:
        return None


def clear_adc_token_cache() -> None:
    """Clear the in-process ADC access token TTL cache."""
    with _ADC_TOKEN_LOCK:
        _ADC_TOKEN_CACHE.clear()


def _fetch_adc_access_token(
    timeout_seconds: float,
    runner: CommandRunner,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    with _ADC_TOKEN_LOCK:
        now = float(clock())
        alive: list[tuple[Any, str, float]] = []
        cached_token: str | None = None
        for ref, tok, expires_at in _ADC_TOKEN_CACHE:
            target = ref()
            if target is None or now >= expires_at:
                continue
            alive.append((ref, tok, expires_at))
            if target is runner and cached_token is None:
                cached_token = tok
        _ADC_TOKEN_CACHE[:] = alive
        if cached_token is not None:
            return cached_token

        exit_code, stdout, stderr, _ = runner(GCLOUD_ADC_TOKEN_ARGS, timeout_seconds)
        if exit_code != EXIT_OK:
            detail = truncate_text(stderr.decode(UTF8_ENCODING, errors="replace"))
            raise PolicyRefusedError(
                f"Unable to obtain ADC access token (exit {exit_code}): {detail}",
                rule_id=RULE_AUTH_REQUIRED,
            )
        token = stdout.decode(UTF8_ENCODING, errors="replace").strip()
        if not token:
            raise PolicyRefusedError("ADC access token output was empty.", rule_id=RULE_AUTH_REQUIRED)

        ref = _make_weak_ref(runner)
        if ref is not None:
            _ADC_TOKEN_CACHE.append((ref, token, float(clock()) + ADC_TOKEN_TTL_SECONDS))
            if len(_ADC_TOKEN_CACHE) > ADC_TOKEN_CACHE_MAX_ENTRIES:
                del _ADC_TOKEN_CACHE[: len(_ADC_TOKEN_CACHE) - ADC_TOKEN_CACHE_MAX_ENTRIES]
        return token


def _default_adc_session_factory() -> Any:
    import requests

    session = requests.Session()
    session.max_redirects = 0
    return session


def _strip_query_keys(query: str, keys: frozenset[str]) -> str:
    """Drop query pieces (split on `&` and `;`) whose decoded, BOM-stripped key is in *keys*."""
    if not query:
        return ""
    kept: list[str] = []
    for pair in query.split(QUERY_PAIR_SEP):
        staying: list[str] = []
        for piece in pair.split(QUERY_PIECE_SEP):
            decoded_key = unquote_plus(piece.partition("=")[0]).lstrip(QUERY_KEY_BOM).lower()
            if decoded_key not in keys:
                staying.append(piece)
        rest = QUERY_PIECE_SEP.join(staying)
        if rest:
            kept.append(rest)
    return QUERY_PAIR_SEP.join(kept)


def strip_credential_query_keys(query: str) -> str:
    """Remove credential-substituting query keys (bare and `$`-prefixed, `&` or `;`)."""
    return _strip_query_keys(query, CREDENTIAL_QUERY_KEYS)


def _append_upstream_fields(query: str, rule_id: str) -> str:
    fields = api_policy.upstream_fields(rule_id)
    if not fields:
        return query
    stripped = _strip_query_keys(query, FIELDS_QUERY_KEYS)
    encoded = f"{FIELDS_QUERY_KEY}{quote(fields, safe=FIELDS_SAFE_CHARS)}"
    return f"{stripped}{QUERY_PAIR_SEP}{encoded}" if stripped else encoded


def _decode_response_body(raw_bytes: bytes) -> Any:
    if not raw_bytes:
        return {}
    try:
        return json.loads(raw_bytes.decode(UTF8_ENCODING))
    except (ValueError, UnicodeDecodeError):
        return raw_bytes.decode(UTF8_ENCODING, errors="replace")


def _call_with_optional_stream(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, stream=True, **kwargs)
    except TypeError as exc:
        if "stream" not in str(exc):
            raise
        return fn(*args, **kwargs)


def _close_response_quietly(response: Any) -> None:
    close_fn = getattr(response, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _read_bounded_response(
    response: Any,
    host: str,
    rel_path: str,
    *,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> bytes:
    iter_content = getattr(response, "iter_content", None)
    if callable(iter_content):
        chunks: list[bytes] = []
        total = 0
        try:
            for chunk in iter_content(chunk_size=HTTP_CHUNK_BYTES):
                if not chunk:
                    continue
                if isinstance(chunk, str):
                    chunk = chunk.encode(UTF8_ENCODING)
                total += len(chunk)
                if total > max_bytes:
                    raise FleetQueryError(f"Response from {host}/{rel_path} exceeds {max_bytes} bytes")
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            _close_response_quietly(response)
    raw_bytes = getattr(response, "content", b"")
    if isinstance(raw_bytes, str):
        raw_bytes = raw_bytes.encode(UTF8_ENCODING)
    if len(raw_bytes) > max_bytes:
        raise FleetQueryError(f"Response from {host}/{rel_path} exceeds {max_bytes} bytes")
    return raw_bytes


def _retry_delay_seconds(response: Any, attempt: int, timeout_seconds: float) -> float:
    headers = getattr(response, "headers", None)
    if isinstance(headers, Mapping):
        raw_after = headers.get("Retry-After") or headers.get("retry-after")
        if raw_after is not None:
            try:
                parsed = float(str(raw_after).strip())
                if parsed > 0:
                    return min(parsed, timeout_seconds, MAX_RETRY_AFTER_SECONDS)
            except ValueError:
                pass
    base = RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)]
    return min(base * random.uniform(0.75, 1.25), timeout_seconds)


def _with_page_token_query(query: str, page_token: str) -> str:
    pairs = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k != PAGE_TOKEN_KEY]
    if page_token:
        pairs.append((PAGE_TOKEN_KEY, page_token))
    return urlencode(pairs)


def _find_list_field(data: Mapping[str, Any]) -> str | None:
    for key in PREFERRED_LIST_KEYS:
        if isinstance(data.get(key), list):
            return key
    for key, val in data.items():
        if key not in NON_ITEM_LIST_KEYS and isinstance(val, list):
            return key
    return None


def _merge_aggregated_items(
    target: dict[str, Any],
    incoming: Mapping[str, Any],
) -> None:
    """Merge Compute Engine `aggregated/*` `items` dict keyed by region/zone scope."""
    for scope_key, scope_val in incoming.items():
        if scope_key not in target:
            target[scope_key] = copy.deepcopy(scope_val)
            continue
        existing = target[scope_key]
        if isinstance(existing, dict) and isinstance(scope_val, Mapping):
            for field_key, field_val in scope_val.items():
                if isinstance(field_val, list) and isinstance(existing.get(field_key), list):
                    existing[field_key].extend(copy.deepcopy(field_val))
                elif field_key not in existing or (
                    field_key != "warning" and field_val is not None
                ):
                    existing[field_key] = copy.deepcopy(field_val)
        else:
            target[scope_key] = copy.deepcopy(scope_val)


def _cap_aggregated_items(items: dict[str, Any], max_items: int) -> tuple[int, bool]:
    """Count and optionally truncate nested list entries inside an aggregated `items` dict."""
    total = 0
    was_trimmed = False
    for scope_val in items.values():
        if not isinstance(scope_val, dict):
            continue
        for field_key, field_val in scope_val.items():
            if field_key in NON_ITEM_LIST_KEYS or field_key == "warning" or not isinstance(field_val, list):
                continue
            remaining = max(0, max_items - total)
            if len(field_val) > remaining:
                scope_val[field_key] = field_val[:remaining]
                total += remaining
                was_trimmed = True
            else:
                total += len(field_val)
    return total, was_trimmed


def load_projects_file(path: str) -> list[str]:
    """Load GCP project IDs from a newline-delimited file, JSON list, or `-` stdin."""
    cleaned = path.strip()
    if cleaned == STDIN_SENTINEL:
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            raw = buf.read(MAX_PROJECTS_FILE_BYTES + 1)
        else:
            raw = sys.stdin.read(MAX_PROJECTS_FILE_BYTES + 1).encode(UTF8_ENCODING)
    else:
        file_path = Path(cleaned)
        if not file_path.is_file():
            raise InvalidQueryError(f"Projects file not found: {path}")
        try:
            if file_path.stat().st_size > MAX_PROJECTS_FILE_BYTES:
                raise InvalidQueryError(f"Projects file exceeds {MAX_PROJECTS_FILE_BYTES} bytes")
            with file_path.open("rb") as handle:
                raw = handle.read(MAX_PROJECTS_FILE_BYTES + 1)
        except OSError as exc:
            raise InvalidQueryError(f"Unable to read projects file {path!r}: {exc}") from exc
    if len(raw) > MAX_PROJECTS_FILE_BYTES:
        raise InvalidQueryError(f"Projects file exceeds {MAX_PROJECTS_FILE_BYTES} bytes")
    try:
        text = raw.decode(UTF8_ENCODING)
    except UnicodeDecodeError as exc:
        raise InvalidQueryError(f"Projects file {path!r} is not valid UTF-8: {exc}") from exc
    stripped = text.strip()
    if not stripped:
        return []
    items: list[str] = []
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except ValueError as exc:
            raise InvalidQueryError(f"Invalid JSON in projects file {path!r}: {exc}") from exc
        if not isinstance(parsed, list) or not all(isinstance(p, str) for p in parsed):
            raise InvalidQueryError(f"Projects JSON file {path!r} must be a list of project ID strings")
        items = [p.strip() for p in parsed if p.strip()]
    else:
        for line in text.splitlines():
            entry = line.strip()
            if entry and not entry.startswith("#"):
                items.append(entry)
    return items


def _normalize_projects(projects: Sequence[str] | None, projects_file: str | None) -> list[str]:
    raw_items: list[str] = []
    if projects_file:
        raw_items.extend(load_projects_file(projects_file))
    for item in projects or ():
        cleaned = item.strip()
        if cleaned:
            raw_items.append(cleaned)
    seen: set[str] = set()
    ordered: list[str] = []
    for proj in raw_items:
        if not PROJECT_PATTERN.fullmatch(proj):
            raise InvalidQueryError(f"Invalid project {proj!r}")
        if proj not in seen:
            seen.add(proj)
            ordered.append(proj)
    return ordered


def _execute_http_with_retries(
    *,
    resolved_mode: str,
    upper_method: str,
    host: str,
    rel_path: str,
    query: str,
    rule_id: str,
    request_body: Any,
    cleaned_project: str | None,
    timeout_seconds: float,
    max_retries: int,
    runner: CommandRunner,
    broker_session_factory: Callable[[], Any] | None,
    adc_session_factory: Callable[[], Any] | None,
    sleep_fn: Callable[[float], None],
    clock: Callable[[], float],
) -> tuple[int, bytes, int, str]:
    sanitized_query = strip_credential_query_keys(query)
    evidence_url = f"{HTTPS_SCHEME}{SCHEME_MARKER}{host}/{rel_path}" + (
        f"?{sanitized_query}" if sanitized_query else ""
    )
    started = time.monotonic()
    last_status = 0
    last_bytes = b""

    for attempt in range(max_retries + 1):
        try:
            if resolved_mode == AUTH_MODE_BROKER:
                broker_url = f"{HTTPS_SCHEME}{SCHEME_MARKER}{host}/{rel_path}" + (f"?{query}" if query else "")
                session = broker_session_factory() if broker_session_factory else credential_proxy_client.ApiSession()
                if upper_method == METHOD_GET:
                    response = _call_with_optional_stream(session.get, broker_url, timeout=timeout_seconds)
                else:
                    response = _call_with_optional_stream(
                        session.post, broker_url, json=request_body, timeout=timeout_seconds
                    )
            else:
                adc_query = (
                    _append_upstream_fields(sanitized_query, rule_id)
                    if upper_method == METHOD_GET
                    else sanitized_query
                )
                adc_url = f"{HTTPS_SCHEME}{SCHEME_MARKER}{host}/{rel_path}" + (f"?{adc_query}" if adc_query else "")
                access_token = _fetch_adc_access_token(
                    min(timeout_seconds, DEFAULT_SUBPROCESS_TIMEOUT_SECONDS),
                    runner,
                    clock=clock,
                )
                headers = {
                    AUTHORIZATION_HEADER: f"{BEARER_PREFIX}{access_token}",
                    ACCEPT_HEADER: ACCEPT_JSON,
                }
                if cleaned_project:
                    headers[USER_PROJECT_HEADER] = cleaned_project
                session = adc_session_factory() if adc_session_factory else _default_adc_session_factory()
                if hasattr(session, "max_redirects"):
                    session.max_redirects = 0
                if upper_method == METHOD_GET:
                    response = _call_with_optional_stream(
                        session.get, adc_url, headers=headers, timeout=timeout_seconds, allow_redirects=False
                    )
                else:
                    response = _call_with_optional_stream(
                        session.post,
                        adc_url,
                        headers=headers,
                        json=request_body,
                        timeout=timeout_seconds,
                        allow_redirects=False,
                    )
        except credential_proxy_client.TokenUnavailable as exc:
            raise PolicyRefusedError(f"Broker caller token unavailable: {exc}", rule_id=RULE_AUTH_REQUIRED) from exc
        except PolicyRefusedError:
            raise
        except Exception as exc:
            # Never expose raw exception messages that might contain request headers or URLs.
            parsed_err = f"{type(exc).__name__} while calling {host}/{rel_path}"
            raise FleetQueryError(parsed_err) from exc

        status_code = int(getattr(response, "status_code", 0))
        if status_code in RETRYABLE_STATUS_CODES and attempt < max_retries:
            delay = _retry_delay_seconds(response, attempt, timeout_seconds)
            _close_response_quietly(response)
            sleep_fn(delay)
            continue

        raw_bytes = _read_bounded_response(response, host, rel_path, max_bytes=MAX_RESPONSE_BYTES)
        last_status = status_code
        last_bytes = raw_bytes
        break

    duration_ms = int(round((time.monotonic() - started) * MILLISECONDS_PER_SECOND))
    return last_status, last_bytes, duration_ms, evidence_url


def query_gcp(
    *,
    path: str,
    method: str = METHOD_GET,
    body_file: str | None = None,
    body: Any = None,
    project: str | None = None,
    projects: Sequence[str] | None = None,
    projects_file: str | None = None,
    paginate: bool = False,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_items: int | None = None,
    max_workers: int = DEFAULT_GCP_MAX_WORKERS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    auth_mode: str = AUTH_MODE_AUTO,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    cache_dir: str | None = None,
    cache_ttl: float = DEFAULT_CACHE_TTL_SECONDS,
    environ: Mapping[str, str] | None = None,
    runner: CommandRunner = run_subprocess,
    broker_session_factory: Callable[[], Any] | None = None,
    adc_session_factory: Callable[[], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Execute one strictly allowlisted read-only Google Cloud REST call (optionally paginated or across projects)."""
    env = os.environ if environ is None else environ
    upper_method = method.strip().upper()
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise InvalidQueryError("--timeout must be > 0")
    if max_pages < 1:
        raise InvalidQueryError("--max-pages must be >= 1")
    if max_items is not None and max_items < 0:
        raise InvalidQueryError("--max-items must be >= 0")
    if max_workers < 1:
        raise InvalidQueryError("--max-workers must be >= 1")
    if max_retries < 0:
        raise InvalidQueryError("--max-retries must be >= 0")
    if upper_method not in ALLOWED_METHODS:
        raise PolicyRefusedError(
            f"HTTP method {upper_method!r} is refused; only GET and allowlisted POST are permitted.",
            rule_id=api_policy.RULE_METHOD,
        )

    multi_mode = bool(projects is not None or projects_file is not None)
    if multi_mode:
        target_projects = _normalize_projects(projects, projects_file)
        shared_body = body if body is not None else (_load_body(body_file) if upper_method == METHOD_POST else None)
        if upper_method != METHOD_POST and (body_file is not None or body is not None):
            raise InvalidQueryError("GET requests must not include a request body")
        _resolve_auth_mode(auth_mode, env)

        # Fail fast before fan-out if the route itself is refused by api_policy.
        sample_projects = target_projects if target_projects else (["sample-project"] if PROJECT_PLACEHOLDER in path else [""])
        for proj in sample_projects:
            expanded = path.replace(PROJECT_PLACEHOLDER, proj) if PROJECT_PLACEHOLDER in path else path
            p_host, p_rel, p_query = _parse_gcp_path(expanded)
            p_decision = api_policy.evaluate(upper_method, p_host, p_rel, p_query)
            if not p_decision.allowed:
                raise PolicyRefusedError(
                    f"{p_decision.rule_id}: {p_decision.message}",
                    rule_id=p_decision.rule_id,
                )

        per_project_results: dict[str, dict[str, Any]] = {}
        per_project_errors: dict[str, str] = {}
        per_project_refusals: dict[str, PolicyRefusedError] = {}

        def _run_one(proj: str) -> tuple[str, dict[str, Any] | None, str, PolicyRefusedError | None]:
            expanded_path = path.replace(PROJECT_PLACEHOLDER, proj) if PROJECT_PLACEHOLDER in path else path
            try:
                res = query_gcp(
                    path=expanded_path,
                    method=upper_method,
                    body=copy.deepcopy(shared_body) if shared_body is not None else None,
                    project=proj,
                    paginate=paginate,
                    max_pages=max_pages,
                    max_items=max_items,
                    max_retries=max_retries,
                    auth_mode=auth_mode,
                    timeout_seconds=timeout_seconds,
                    cache_dir=cache_dir,
                    cache_ttl=cache_ttl,
                    environ=env,
                    runner=runner,
                    broker_session_factory=broker_session_factory,
                    adc_session_factory=adc_session_factory,
                    sleep_fn=sleep_fn,
                    clock=clock,
                )
                return proj, res, "", None
            except PolicyRefusedError as exc:
                return proj, None, str(exc), exc
            except FleetQueryError as exc:
                return proj, None, str(exc), None

        if target_projects:
            workers = max(1, min(max_workers, MAX_GCP_MAX_WORKERS, len(target_projects)))
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = [executor.submit(_run_one, proj) for proj in target_projects]
                for future in as_completed(futures):
                    proj, res, err, refusal = future.result()
                    if refusal is not None:
                        per_project_refusals[proj] = refusal
                    elif res is not None:
                        per_project_results[proj] = res
                    else:
                        per_project_errors[proj] = err

        if per_project_refusals:
            for proj in target_projects:
                if proj in per_project_refusals:
                    raise per_project_refusals[proj]

        ordered_results: dict[str, dict[str, Any]] = {}
        errors: list[dict[str, str]] = []
        succeeded = 0
        failed = 0
        first_err_status = int(HTTPStatus.INTERNAL_SERVER_ERROR)
        for proj in target_projects:
            if proj in per_project_results:
                res = per_project_results[proj]
                ordered_results[proj] = res
                st = int(res.get("status_code", 0))
                if HTTP_OK_MIN <= st < HTTP_OK_MAX:
                    succeeded += 1
                else:
                    failed += 1
                    if failed == 1 and st > 0:
                        first_err_status = st
                    errors.append({"project": proj, "error": str(res.get("error") or f"HTTP {st}")})
            else:
                failed += 1
                errors.append({"project": proj, "error": per_project_errors.get(proj, "unknown error")})

        return {
            "schema": FLEET_QUERY_SCHEMA,
            "queried_at": utc_now_iso(),
            "resource": path.strip(),
            "method": upper_method,
            "projects_total": len(target_projects),
            "projects_succeeded": succeeded,
            "projects_failed": failed,
            "status_code": HTTP_OK_MIN if (succeeded > 0 or not target_projects) else first_err_status,
            "results": ordered_results,
            "errors": errors,
        }

    if project is not None and project.strip():
        cleaned_project: str | None = project.strip()
        if not PROJECT_PATTERN.fullmatch(cleaned_project):
            raise InvalidQueryError(f"Invalid --project {project!r}")
    else:
        cleaned_project = None

    host, rel_path, query = _parse_gcp_path(path)
    decision = api_policy.evaluate(upper_method, host, rel_path, query)
    if not decision.allowed:
        raise PolicyRefusedError(f"{decision.rule_id}: {decision.message}", rule_id=decision.rule_id)

    request_body: Any = None
    if upper_method == METHOD_POST:
        if decision.rule_id not in ALLOWED_POST_RULES:
            raise PolicyRefusedError(
                f"POST is only permitted for logging.googleapis.com entries:list (got {decision.rule_id}).",
                rule_id=RULE_POST_DISALLOWED,
            )
        request_body = body if body is not None else _load_body(body_file)
        body_decision = api_policy.evaluate_body(decision.rule_id, request_body)
        if not body_decision.allowed:
            raise PolicyRefusedError(
                f"{body_decision.rule_id}: {body_decision.message}",
                rule_id=body_decision.rule_id,
            )
    elif body_file is not None or body is not None:
        raise InvalidQueryError("GET requests must not include a request body")

    resolved_mode = _resolve_auth_mode(auth_mode, env)
    resource_label = f"{host}/{rel_path}"

    cache = FileTTLCache(cache_dir, default_ttl_seconds=cache_ttl)
    cache_key = ""
    if cache.enabled:
        cache_payload: dict[str, Any] = {
            "method": upper_method,
            "host": host,
            "path": rel_path,
            "query": query,
            "body": request_body,
            "project": cleaned_project or "",
        }
        if paginate:
            cache_payload["paginate"] = True
            cache_payload["max_pages"] = max_pages
            cache_payload["max_items"] = max_items
        cache_key = cache.make_key(CACHE_NAMESPACE_GCP, cache_payload)
        hit, cached_value = cache.get(cache_key)
        if hit and isinstance(cached_value, dict):
            result = dict(cached_value)
            result["cached"] = True
            pages = result.get("receipts")
            result["receipt_bundle"] = receipt_bundle([], skipped=len(pages) if isinstance(pages, list) else 1)
            return result

    page_limit = max_pages if paginate else 1
    page_token = ""
    merged_data: Any = None
    last_page_data: Any = None
    list_key: str | None = None
    is_aggregated_dict = False
    page_receipts: list[dict[str, Any]] = []
    truncated = False
    status_code = 0
    is_ok = False
    pages_fetched = 0

    for page_idx in range(page_limit):
        if page_token:
            if upper_method == METHOD_GET:
                page_query = _with_page_token_query(query, page_token)
                page_decision = api_policy.evaluate(upper_method, host, rel_path, page_query)
                if not page_decision.allowed:
                    raise PolicyRefusedError(
                        f"{page_decision.rule_id}: {page_decision.message}",
                        rule_id=page_decision.rule_id,
                    )
                page_body = request_body
            else:
                page_query = query
                page_body = dict(request_body) if isinstance(request_body, Mapping) else request_body
                if isinstance(page_body, dict):
                    page_body[PAGE_TOKEN_KEY] = page_token
                page_body_decision = api_policy.evaluate_body(decision.rule_id, page_body)
                if not page_body_decision.allowed:
                    raise PolicyRefusedError(
                        f"{page_body_decision.rule_id}: {page_body_decision.message}",
                        rule_id=page_body_decision.rule_id,
                    )
        else:
            page_query = query
            page_body = request_body

        status_code, raw_bytes, duration_ms, evidence_url = _execute_http_with_retries(
            resolved_mode=resolved_mode,
            upper_method=upper_method,
            host=host,
            rel_path=rel_path,
            query=page_query,
            rule_id=decision.rule_id,
            request_body=page_body,
            cleaned_project=cleaned_project,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            runner=runner,
            broker_session_factory=broker_session_factory,
            adc_session_factory=adc_session_factory,
            sleep_fn=sleep_fn,
            clock=clock,
        )
        pages_fetched += 1
        is_ok = HTTP_OK_MIN <= status_code < HTTP_OK_MAX

        if is_ok:
            projection = api_policy.response_projection(decision.rule_id)
            if projection is not None:
                projected = projection(raw_bytes)
                if projected is None:
                    raise FleetQueryError(f"Unable to project response body for {decision.rule_id}")
                raw_bytes = projected

        receipt = CommandReceipt.capture(
            command=f"{upper_method} {evidence_url}",
            exit_code=EXIT_OK if is_ok else status_code,
            output=raw_bytes if is_ok and status_code != HTTPStatus.PARTIAL_CONTENT else None,
            duration_ms=duration_ms,
        ).to_dict()
        page_receipts.append(receipt)
        data = _decode_response_body(raw_bytes)
        last_page_data = data

        if not paginate:
            merged_data = data
            break

        if not is_ok:
            merged_data = data if merged_data is None else merged_data
            break

        if isinstance(data, dict):
            next_tok = data.get(NEXT_PAGE_TOKEN_KEY)
            page_token = next_tok.strip() if isinstance(next_tok, str) and next_tok.strip() else ""

            if merged_data is None:
                merged_data = copy.deepcopy(data)
                list_key = _find_list_field(merged_data)
                if list_key is not None:
                    merged_data[list_key] = list(merged_data[list_key])
                elif isinstance(merged_data.get("items"), dict):
                    is_aggregated_dict = True
                elif page_token:
                    # No mergeable container: do not drop page 2+ or strip nextPageToken.
                    truncated = True
                    merged_data[NEXT_PAGE_TOKEN_KEY] = page_token
                    break
            elif isinstance(merged_data, dict):
                if is_aggregated_dict:
                    if isinstance(data.get("items"), dict):
                        _merge_aggregated_items(merged_data["items"], data["items"])
                elif list_key is None:
                    list_key = _find_list_field(data)
                    if list_key is not None:
                        merged_data[list_key] = list(data[list_key])
                    elif isinstance(data.get("items"), dict):
                        merged_data["items"] = copy.deepcopy(data["items"])
                        is_aggregated_dict = True
                    elif page_token:
                        truncated = True
                        merged_data[NEXT_PAGE_TOKEN_KEY] = page_token
                        break
                elif isinstance(data.get(list_key), list):
                    merged_data[list_key].extend(data[list_key])

            if max_items is not None and isinstance(merged_data, dict):
                if list_key is not None:
                    if len(merged_data[list_key]) >= max_items:
                        if len(merged_data[list_key]) > max_items or page_token:
                            truncated = True
                        merged_data[list_key] = merged_data[list_key][:max_items]
                        if page_token:
                            merged_data[NEXT_PAGE_TOKEN_KEY] = page_token
                        else:
                            merged_data.pop(NEXT_PAGE_TOKEN_KEY, None)
                        break
                elif is_aggregated_dict and isinstance(merged_data.get("items"), dict):
                    agg_count, was_trimmed = _cap_aggregated_items(merged_data["items"], max_items)
                    if agg_count >= max_items:
                        if was_trimmed or page_token:
                            truncated = True
                        if page_token:
                            merged_data[NEXT_PAGE_TOKEN_KEY] = page_token
                        else:
                            merged_data.pop(NEXT_PAGE_TOKEN_KEY, None)
                        break

            if not page_token:
                if isinstance(merged_data, dict):
                    merged_data.pop(NEXT_PAGE_TOKEN_KEY, None)
                break
            if page_idx == page_limit - 1:
                truncated = True
                if isinstance(merged_data, dict):
                    merged_data[NEXT_PAGE_TOKEN_KEY] = page_token
                break
        else:
            merged_data = data
            break

    payload: dict[str, Any] = {
        "schema": FLEET_QUERY_SCHEMA,
        "queried_at": utc_now_iso(),
        "resource": resource_label,
        "method": upper_method,
        "host": host,
        "path": rel_path,
        "rule_id": decision.rule_id,
        "auth_mode": resolved_mode,
        "status_code": status_code,
        "cached": False,
        "data": merged_data,
        "receipt": page_receipts[-1],
        "error": "" if is_ok else f"HTTP {status_code} from {host}/{rel_path}",
    }
    if paginate:
        payload["pages_fetched"] = pages_fetched
        payload["truncated"] = truncated
        payload["receipts"] = page_receipts

    if (
        status_code == int(HTTPStatus.FORBIDDEN)
        and isinstance(last_page_data, dict)
        and last_page_data.get("code") == BROKER_POLICY_BLOCKED_CODE
    ):
        raise PolicyRefusedError(
            str(last_page_data.get("message") or "Credential broker refused request."),
            rule_id=str(last_page_data.get("rule") or ""),
            payload=payload,
        )

    if is_ok and cache.enabled and cache_key:
        cache.set(cache_key, payload)
    payload["receipt_bundle"] = receipt_bundle(page_receipts)
    return payload


def validate_gcp_url_parts(raw_url: str) -> tuple[str, str, str]:
    """Validate and split a bare `host/path?query` string (for callers reusing gcp validation)."""
    parsed = urlsplit(raw_url)
    if parsed.scheme:
        raise InvalidQueryError("Expected bare host/path without scheme")
    return _parse_gcp_path(raw_url)
