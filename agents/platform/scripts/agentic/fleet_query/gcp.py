"""Strictly read-only Google Cloud REST wrapper with allowlist and auth-mode enforcement."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Mapping
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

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
    sha256_hex,
    truncate_text,
    utc_now_iso,
)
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
DOT_SEGMENT = ".."
STDIN_SENTINEL = "-"
CACHE_NAMESPACE_GCP = "gcp"
MAX_BODY_BYTES = 1_048_576
RULE_AUTH_REQUIRED = "gcp.auth.required"
RULE_POST_DISALLOWED = "gcp.api.post-disallowed"
BROKER_POLICY_BLOCKED_CODE = "SECURITY_POLICY_BLOCKED"
HTTP_OK_MIN = int(HTTPStatus.OK)
HTTP_OK_MAX = int(HTTPStatus.MULTIPLE_CHOICES)
ASCII_CONTROL_LIMIT = 32
FIELDS_SAFE_CHARS = ",()"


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


def _fetch_adc_access_token(
    timeout_seconds: float,
    runner: CommandRunner,
) -> str:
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
    return token


def _default_adc_session_factory() -> Any:
    import requests

    session = requests.Session()
    session.max_redirects = 0
    return session


def _append_upstream_fields(query: str, rule_id: str) -> str:
    fields = api_policy.upstream_fields(rule_id)
    if not fields:
        return query
    if FIELDS_QUERY_KEY in query:
        return query
    encoded = f"{FIELDS_QUERY_KEY}{quote(fields, safe=FIELDS_SAFE_CHARS)}"
    return f"{query}&{encoded}" if query else encoded


def _decode_response_body(raw_bytes: bytes) -> Any:
    if not raw_bytes:
        return {}
    try:
        return json.loads(raw_bytes.decode(UTF8_ENCODING))
    except (ValueError, UnicodeDecodeError):
        return raw_bytes.decode(UTF8_ENCODING, errors="replace")


def query_gcp(
    *,
    path: str,
    method: str = METHOD_GET,
    body_file: str | None = None,
    body: Any = None,
    project: str | None = None,
    auth_mode: str = AUTH_MODE_AUTO,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    cache_dir: str | None = None,
    cache_ttl: float = DEFAULT_CACHE_TTL_SECONDS,
    environ: Mapping[str, str] | None = None,
    runner: CommandRunner = run_subprocess,
    broker_session_factory: Callable[[], Any] | None = None,
    adc_session_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Execute one strictly allowlisted read-only Google Cloud REST call."""
    env = os.environ if environ is None else environ
    upper_method = method.strip().upper()
    if timeout_seconds <= 0:
        raise InvalidQueryError("--timeout must be > 0")
    if upper_method not in ALLOWED_METHODS:
        raise PolicyRefusedError(
            f"HTTP method {upper_method!r} is refused; only GET and allowlisted POST are permitted.",
            rule_id=api_policy.RULE_METHOD,
        )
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
    evidence_url = f"{HTTPS_SCHEME}{SCHEME_MARKER}{host}/{rel_path}" + (f"?{query}" if query else "")
    resource_label = f"{host}/{rel_path}"

    cache = FileTTLCache(cache_dir, default_ttl_seconds=cache_ttl)
    cache_key = ""
    if cache.enabled:
        cache_key = cache.make_key(
            CACHE_NAMESPACE_GCP,
            {
                "method": upper_method,
                "host": host,
                "path": rel_path,
                "query": query,
                "body": request_body,
                "project": cleaned_project or "",
            },
        )
        hit, cached_value = cache.get(cache_key)
        if hit and isinstance(cached_value, dict):
            result = dict(cached_value)
            result["cached"] = True
            return result

    started = time.monotonic()
    try:
        if resolved_mode == AUTH_MODE_BROKER:
            session = broker_session_factory() if broker_session_factory else credential_proxy_client.ApiSession()
            if upper_method == METHOD_GET:
                response = session.get(evidence_url, timeout=timeout_seconds)
            else:
                response = session.post(evidence_url, json=request_body, timeout=timeout_seconds)
        else:
            adc_query = _append_upstream_fields(query, decision.rule_id) if upper_method == METHOD_GET else query
            adc_url = f"{HTTPS_SCHEME}{SCHEME_MARKER}{host}/{rel_path}" + (f"?{adc_query}" if adc_query else "")
            access_token = _fetch_adc_access_token(
                min(timeout_seconds, DEFAULT_SUBPROCESS_TIMEOUT_SECONDS),
                runner,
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
                response = session.get(adc_url, headers=headers, timeout=timeout_seconds, allow_redirects=False)
            else:
                response = session.post(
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

    duration_ms = int(round((time.monotonic() - started) * MILLISECONDS_PER_SECOND))
    status_code = int(getattr(response, "status_code", 0))
    raw_bytes = getattr(response, "content", b"")
    if isinstance(raw_bytes, str):
        raw_bytes = raw_bytes.encode(UTF8_ENCODING)
    is_ok = HTTP_OK_MIN <= status_code < HTTP_OK_MAX

    if is_ok:
        projection = api_policy.response_projection(decision.rule_id)
        if projection is not None:
            projected = projection(raw_bytes)
            if projected is None:
                raise FleetQueryError(f"Unable to project response body for {decision.rule_id}")
            raw_bytes = projected

    data = _decode_response_body(raw_bytes)
    receipt = CommandReceipt(
        command=f"{upper_method} {evidence_url}",
        exit_code=EXIT_OK if is_ok else status_code,
        stdout_sha256=sha256_hex(raw_bytes),
        duration_ms=duration_ms,
    )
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
        "data": data,
        "receipt": receipt.to_dict(),
        "error": "" if is_ok else f"HTTP {status_code} from {host}/{rel_path}",
    }

    if (
        status_code == int(HTTPStatus.FORBIDDEN)
        and isinstance(data, dict)
        and data.get("code") == BROKER_POLICY_BLOCKED_CODE
    ):
        raise PolicyRefusedError(
            str(data.get("message") or "Credential broker refused request."),
            rule_id=str(data.get("rule") or ""),
            payload=payload,
        )

    if is_ok and cache.enabled and cache_key:
        cache.set(cache_key, payload)
    return payload


def validate_gcp_url_parts(raw_url: str) -> tuple[str, str, str]:
    """Validate and split a bare `host/path?query` string (for callers reusing gcp validation)."""
    parsed = urlsplit(raw_url)
    if parsed.scheme:
        raise InvalidQueryError("Expected bare host/path without scheme")
    return _parse_gcp_path(raw_url)
