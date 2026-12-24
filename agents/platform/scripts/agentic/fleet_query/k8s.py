"""Multi-cluster, strictly read-only, paginated Kubernetes scatter-gather queries."""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import shlex
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, unquote_plus, urlencode, urlsplit

from . import (
    DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    EXIT_OK,
    FLEET_QUERY_SCHEMA,
    JSON_COMPACT_SEPARATORS,
    UTF8_ENCODING,
    CommandReceipt,
    InvalidQueryError,
    PolicyRefusedError,
    canonical_json,
    sha256_hex,
    truncate_text,
    utc_now_iso,
)
from ..receipts import MAX_SAMPLE, receipt_bundle
from .cache import DEFAULT_CACHE_TTL_SECONDS, FileTTLCache
from .discovery import (
    CURSOR_INCLUSIVE_PREFIX,
    ClusterTarget,
    CommandRunner,
    KUBECTL_BIN,
    filter_targets,
    paginate_targets,
    resolve_targets,
    run_subprocess,
    shard_targets,
)

KUBECTL_GET = "get"
KUBECTL_RAW = "--raw"
KUBECTL_API_RESOURCES = "api-resources"
KUBECTL_NO_HEADERS = "--no-headers"
RAW_API_CORE_PREFIX = "/api/"
RAW_API_GROUP_PREFIX = "/apis/"
CORE_API_VERSION = "v1"
NAMESPACES_SEGMENT = "namespaces"
LIMIT_QUERY_KEY = "limit"
CONTINUE_QUERY_KEY = "continue"
LABEL_SELECTOR_QUERY_KEY = "labelSelector"
FIELD_SELECTOR_QUERY_KEY = "fieldSelector"
RESOURCE_VERSION_QUERY_KEY = "resourceVersion"
CACHE_NAMESPACE_K8S = "k8s"
CACHE_NAMESPACE_K8S_CLUSTER = "k8s-cluster"
CACHE_NAMESPACE_API_RESOURCE = "k8s-api-resource"
API_RESOURCE_CACHE_TTL_SECONDS = 3600.0
BROKER_URL_ENV = "CREDENTIAL_PROXY_URL"
BROKER_EXEC_URL_ENV = "CREDENTIAL_PROXY_EXEC_URL"
KUBECTL_CHUNK_SIZE_FLAG = "--chunk-size"
KUBECTL_ALL_NAMESPACES_FLAG = "-A"
KUBECTL_NAMESPACE_FLAG = "-n"
KUBECTL_OUTPUT_FLAG = "-o"
KUBECTL_OUTPUT_JSON = "json"

DEFAULT_PAGE_SIZE = 200
MIN_PAGE_SIZE = 1
MAX_PAGE_SIZE = 5000
MAX_PAGES_PER_CLUSTER = 500
DEFAULT_MAX_WORKERS = 0
FALLBACK_AUTO_WORKERS = 8
MIN_MAX_WORKERS = 1
MAX_MAX_WORKERS = 32
MIN_REQUEST_TIMEOUT_SECONDS = 1
DEFAULT_MAX_RETRIES = 2
RETRY_BACKOFF_SECONDS = (0.5, 1.5)
CIRCUIT_BREAKER_THRESHOLD = 10
DEFAULT_TOP = 50
RAW_RECEIPTS_OMIT_THRESHOLD = 100
COMPACT_AUTO_CLUSTERS_THRESHOLD = 20
COMPACT_AUTO_BYTES_THRESHOLD = 16_384
DEFAULT_MAX_OUTPUT_BYTES = 131_072
LARGE_FLEET_TIMEOUT_THRESHOLD = 50
DEFAULT_LARGE_FLEET_TIMEOUT_SECONDS = 120.0
DEFERRED_SAMPLE_CAP = 100

PRESSURE_ERROR_RE = re.compile(r"\b429\b|TooManyRequests|RESOURCE_PRESSURE|\bbusy\b", re.IGNORECASE)
TRANSIENT_ERROR_RE = re.compile(r"\b(?:429|503)\b|TooManyRequests|RESOURCE_PRESSURE|ServiceUnavailable", re.IGNORECASE)
GONE_ERROR_RE = re.compile(
    r"\b410\b|\bGone\b|continue token.*expired|resource version.*too old|too old to display",
    re.IGNORECASE,
)
NOT_FOUND_ERROR_RE = re.compile(
    r"\b404\b|NotFound|the server could not find the requested resource",
    re.IGNORECASE,
)
RAW_PATH_REFUSED_ERROR_RE = re.compile(
    r"kubernetes\.raw-path|not a collection a raw read may page",
    re.IGNORECASE,
)
ALLOWED_RAW_QUERY_KEYS = frozenset({
    "limit",
    "continue",
    "labelSelector",
    "fieldSelector",
    "resourceVersion",
    "resourceVersionMatch",
})
_RAW_COLLECTION_PATH_RE = re.compile(
    r"^(?:/api/v1|/apis/[a-z0-9][a-z0-9.-]*/v[0-9]+(?:(?:alpha|beta)[0-9]+)?)"
    r"(?:/namespaces/[a-z0-9][a-z0-9-]*)?/[a-z0-9][a-z0-9-]*\Z"
)
_RAW_QUERY_VALUE_RE = re.compile(r"^[A-Za-z0-9 _.,=:!/+()*-]*\Z")
_MAX_PERCENT_DECODE_ROUNDS = 5

RULE_RESOURCE_REFUSED = "fleet-query.resource-refused"
RULE_PATH_REFUSED = "fleet-query.raw-path-refused"
# Resource names whose raw payloads are refused outright so credentials are never fetched.
BLOCKED_RESOURCE_NAMES = frozenset({"secret", "secrets"})
BLOCKED_KIND_NAMES = frozenset({"secret", "secretlist"})
RESOURCE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.-]*\Z")
API_SEGMENT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.-]*\Z")
NAMESPACE_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
LIST_KIND_SUFFIX = "List"
NONE_GROUP_LABEL = "<none>"
CLUSTER_FIELD_KEY = "cluster"
API_RESOURCES_MIN_COLUMNS = 4
API_RESOURCES_SHORTNAME_COLUMNS = 5
TRUE_LITERAL = "true"
FALSE_LITERAL = "false"
NULL_LITERALS = frozenset({"null", "none"})
DOT_SEGMENT = ".."
DOT_SEPARATOR = "."
KEY_VALUE_SEPARATOR = "="
COMMA_SEPARATOR = ","
ALL_CLUSTERS_MARKER = "*"
ASCII_CONTROL_LIMIT = 32
MIN_QUOTED_LENGTH = 2

OP_EQ = "=="
OP_NE = "!="
OP_GE = ">="
OP_LE = "<="
OP_GT = ">"
OP_LT = "<"
OP_IN = "in"
OP_NOT_IN = "not_in"
OP_CONTAINS = "contains"
OP_EXISTS = "exists"
OP_NOT_EXISTS = "!exists"
UNARY_SUFFIX_RE = re.compile(r"^(.+?)\s+(!exists|exists)\Z")
UNARY_PREFIX_RE = re.compile(r"^(!exists|exists)(?:\((.+)\)|\s+(.+))\Z")
WORD_OP_RE = re.compile(r"^(.+?)\s+(not_in|contains|in)\s+(.+)\Z")
CMP_OP_RE = re.compile(r"^(.+?)\s*(==|!=|>=|<=|>|<)\s*(.*)\Z")


@dataclass(frozen=True)
class ResourceSpec:
    """Resolved Kubernetes API resource metadata."""

    plural: str
    group: str
    version: str
    namespaced: bool
    kind: str = ""


# Standard Kubernetes resource coordinates to avoid an extra discovery call on common reads.
KNOWN_RESOURCES: dict[str, ResourceSpec] = {
    "pods": ResourceSpec("pods", "", "v1", True),
    "po": ResourceSpec("pods", "", "v1", True),
    "nodes": ResourceSpec("nodes", "", "v1", False),
    "no": ResourceSpec("nodes", "", "v1", False),
    "namespaces": ResourceSpec("namespaces", "", "v1", False),
    "ns": ResourceSpec("namespaces", "", "v1", False),
    "services": ResourceSpec("services", "", "v1", True),
    "svc": ResourceSpec("services", "", "v1", True),
    "configmaps": ResourceSpec("configmaps", "", "v1", True),
    "cm": ResourceSpec("configmaps", "", "v1", True),
    "serviceaccounts": ResourceSpec("serviceaccounts", "", "v1", True),
    "sa": ResourceSpec("serviceaccounts", "", "v1", True),
    "events": ResourceSpec("events", "", "v1", True),
    "ev": ResourceSpec("events", "", "v1", True),
    "endpoints": ResourceSpec("endpoints", "", "v1", True),
    "ep": ResourceSpec("endpoints", "", "v1", True),
    "persistentvolumes": ResourceSpec("persistentvolumes", "", "v1", False),
    "pv": ResourceSpec("persistentvolumes", "", "v1", False),
    "persistentvolumeclaims": ResourceSpec("persistentvolumeclaims", "", "v1", True),
    "pvc": ResourceSpec("persistentvolumeclaims", "", "v1", True),
    "limitranges": ResourceSpec("limitranges", "", "v1", True),
    "resourcequotas": ResourceSpec("resourcequotas", "", "v1", True),
    "deployments": ResourceSpec("deployments", "apps", "v1", True),
    "deploy": ResourceSpec("deployments", "apps", "v1", True),
    "daemonsets": ResourceSpec("daemonsets", "apps", "v1", True),
    "ds": ResourceSpec("daemonsets", "apps", "v1", True),
    "statefulsets": ResourceSpec("statefulsets", "apps", "v1", True),
    "sts": ResourceSpec("statefulsets", "apps", "v1", True),
    "replicasets": ResourceSpec("replicasets", "apps", "v1", True),
    "rs": ResourceSpec("replicasets", "apps", "v1", True),
    "jobs": ResourceSpec("jobs", "batch", "v1", True),
    "cronjobs": ResourceSpec("cronjobs", "batch", "v1", True),
    "cj": ResourceSpec("cronjobs", "batch", "v1", True),
    "ingresses": ResourceSpec("ingresses", "networking.k8s.io", "v1", True),
    "ing": ResourceSpec("ingresses", "networking.k8s.io", "v1", True),
    "ingressclasses": ResourceSpec("ingressclasses", "networking.k8s.io", "v1", False),
    "networkpolicies": ResourceSpec("networkpolicies", "networking.k8s.io", "v1", True),
    "netpol": ResourceSpec("networkpolicies", "networking.k8s.io", "v1", True),
    "poddisruptionbudgets": ResourceSpec("poddisruptionbudgets", "policy", "v1", True),
    "pdb": ResourceSpec("poddisruptionbudgets", "policy", "v1", True),
    "horizontalpodautoscalers": ResourceSpec("horizontalpodautoscalers", "autoscaling", "v2", True),
    "hpa": ResourceSpec("horizontalpodautoscalers", "autoscaling", "v2", True),
    "roles": ResourceSpec("roles", "rbac.authorization.k8s.io", "v1", True),
    "rolebindings": ResourceSpec("rolebindings", "rbac.authorization.k8s.io", "v1", True),
    "clusterroles": ResourceSpec("clusterroles", "rbac.authorization.k8s.io", "v1", False),
    "clusterrolebindings": ResourceSpec("clusterrolebindings", "rbac.authorization.k8s.io", "v1", False),
    "storageclasses": ResourceSpec("storageclasses", "storage.k8s.io", "v1", False),
    "sc": ResourceSpec("storageclasses", "storage.k8s.io", "v1", False),
    "customresourcedefinitions": ResourceSpec("customresourcedefinitions", "apiextensions.k8s.io", "v1", False),
    "crd": ResourceSpec("customresourcedefinitions", "apiextensions.k8s.io", "v1", False),
    "crds": ResourceSpec("customresourcedefinitions", "apiextensions.k8s.io", "v1", False),
    "validatingwebhookconfigurations": ResourceSpec(
        "validatingwebhookconfigurations", "admissionregistration.k8s.io", "v1", False
    ),
    "mutatingwebhookconfigurations": ResourceSpec(
        "mutatingwebhookconfigurations", "admissionregistration.k8s.io", "v1", False
    ),
    "leases": ResourceSpec("leases", "coordination.k8s.io", "v1", True),
    "endpointslices": ResourceSpec("endpointslices", "discovery.k8s.io", "v1", True),
    "priorityclasses": ResourceSpec("priorityclasses", "scheduling.k8s.io", "v1", False),
    "runtimeclasses": ResourceSpec("runtimeclasses", "node.k8s.io", "v1", False),
}


@dataclass(frozen=True)
class FieldSpec:
    """One projected output column mapped from a dot-path expression."""

    alias: str
    path: str
    tokens: tuple[Any, ...]


_UNSET = object()


@dataclass(frozen=True)
class Predicate:
    """One `--where` filter expression with pre-parsed comparison literals."""

    path: str
    tokens: tuple[Any, ...]
    operator: str
    raw_value: str
    scalar_value: Any = _UNSET
    list_value: tuple[Any, ...] | Any = _UNSET
    needle: str | Any = _UNSET

    def __post_init__(self) -> None:
        if self.scalar_value is _UNSET:
            if self.operator in (OP_EXISTS, OP_NOT_EXISTS, OP_IN, OP_NOT_IN):
                object.__setattr__(self, "scalar_value", None)
            else:
                object.__setattr__(self, "scalar_value", _parse_scalar_literal(self.raw_value))
        if self.list_value is _UNSET:
            if self.operator in (OP_IN, OP_NOT_IN):
                object.__setattr__(self, "list_value", tuple(_parse_list_literal(self.raw_value)))
            else:
                object.__setattr__(self, "list_value", ())
        if self.needle is _UNSET:
            if self.operator == OP_CONTAINS:
                object.__setattr__(self, "needle", _strip_quotes(self.raw_value))
            else:
                object.__setattr__(self, "needle", "")


def resolve_max_workers(
    max_workers: int = DEFAULT_MAX_WORKERS,
    *,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Resolve effective cluster concurrency (0 = auto via `broker_admission.sweep_width()` when broker is set)."""
    if max_workers < 0:
        raise InvalidQueryError("--max-workers must be >= 0")
    if max_workers > 0:
        return min(max_workers, MAX_MAX_WORKERS)
    env = os.environ if environ is None else environ
    if env.get(BROKER_URL_ENV, "").strip():
        try:
            import broker_admission

            width = int(broker_admission.sweep_width())
            if width >= MIN_MAX_WORKERS:
                return min(width, MAX_MAX_WORKERS)
        except Exception:
            pass
    return FALLBACK_AUTO_WORKERS


def compute_receipt_summary(receipts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute `{count, ok, failed, sha256}` with a deterministic SHA-256 Merkle root over *receipts*."""
    count = len(receipts)
    ok = sum(1 for r in receipts if r.get("exit_code") == EXIT_OK)
    failed = count - ok
    if not receipts:
        digest = sha256_hex(b"")
    else:
        leaves = [hashlib.sha256(canonical_json(r).encode(UTF8_ENCODING)).digest() for r in receipts]
        while len(leaves) > 1:
            if len(leaves) % 2 == 1:
                leaves.append(leaves[-1])
            leaves = [hashlib.sha256(leaves[i] + leaves[i + 1]).digest() for i in range(0, len(leaves), 2)]
        digest = leaves[0].hex()
    return {"count": count, "ok": ok, "failed": failed, "sha256": digest}


def _is_blocked_resource_token(token: str) -> bool:
    normalized = token.strip().lower().split(DOT_SEPARATOR, 1)[0]
    return normalized in BLOCKED_RESOURCE_NAMES


def _refused_envelope(resource: str, message: str, rule_id: str) -> dict[str, Any]:
    return {
        "schema": FLEET_QUERY_SCHEMA,
        "queried_at": utc_now_iso(),
        "resource": resource,
        "clusters_total": 0,
        "clusters_succeeded": 0,
        "clusters_failed": 0,
        "clusters_deferred": 0,
        "clusters_excluded": [],
        "truncated": False,
        "api_truncated": False,
        "row_limit_reached": False,
        "items_scanned": 0,
        "items_matched": 0,
        "rows": [],
        "aggregates": {"total": 0, "by_cluster": {}},
        "receipt_summary": compute_receipt_summary(()),
        "receipts": [],
        "next_cursor": "",
        "errors": [{"cluster": ALL_CLUSTERS_MARKER, "rule": rule_id, "error": message}],
    }


def _is_blocked_resource_spec(spec: ResourceSpec) -> bool:
    return _is_blocked_resource_token(spec.plural) or spec.kind.strip().lower() in BLOCKED_KIND_NAMES


def _iteratively_unquote(value: str) -> tuple[str, bool]:
    """Percent-decode *value* until stable; returns `(decoded, stabilized)`."""
    current = value
    for _ in range(_MAX_PERCENT_DECODE_ROUNDS):
        nxt = unquote(current)
        if nxt == current:
            return current, True
        current = nxt
    return current, False


def _validate_raw_path(raw_path: str) -> tuple[str, list[tuple[str, str]]]:
    if any(ch.isspace() or ord(ch) < ASCII_CONTROL_LIMIT for ch in raw_path):
        raise InvalidQueryError(f"Raw Kubernetes path contains whitespace or control characters: {raw_path!r}")
    parts = urlsplit(raw_path)
    if parts.scheme or parts.netloc:
        raise InvalidQueryError(f"Raw Kubernetes path must be relative (no scheme or host): {raw_path!r}")
    if parts.fragment:
        raise PolicyRefusedError(
            f"Raw Kubernetes path must not contain a fragment: {raw_path!r}",
            rule_id=RULE_PATH_REFUSED,
            payload=_refused_envelope(raw_path, "raw path fragment refused", RULE_PATH_REFUSED),
        )
    path_only = parts.path
    if not (path_only.startswith(RAW_API_CORE_PREFIX) or path_only.startswith(RAW_API_GROUP_PREFIX)):
        raise PolicyRefusedError(
            f"Raw Kubernetes path must start with {RAW_API_CORE_PREFIX} or {RAW_API_GROUP_PREFIX}",
            rule_id=RULE_PATH_REFUSED,
            payload=_refused_envelope(raw_path, "raw path outside /api/ or /apis/", RULE_PATH_REFUSED),
        )
    raw_segments = [seg for seg in path_only.split("/") if seg]
    for raw_seg in raw_segments:
        decoded_seg, stabilized = _iteratively_unquote(raw_seg)
        if not stabilized or "%" in decoded_seg or "\\" in decoded_seg:
            raise PolicyRefusedError(
                f"Raw Kubernetes path contains disallowed percent-encoding or backslash: {raw_path!r}",
                rule_id=RULE_PATH_REFUSED,
                payload=_refused_envelope(raw_path, "raw path encoding refused", RULE_PATH_REFUSED),
            )
        base_seg = decoded_seg.split(";", 1)[0]
        if _is_blocked_resource_token(base_seg):
            msg = "Reading Kubernetes secrets via fleet_query is refused by policy."
            raise PolicyRefusedError(
                msg,
                rule_id=RULE_RESOURCE_REFUSED,
                payload=_refused_envelope(raw_path, msg, RULE_RESOURCE_REFUSED),
            )
        if any(_is_blocked_resource_token(sub.split(";", 1)[0]) for sub in decoded_seg.split("/") if sub):
            msg = "Reading Kubernetes secrets via fleet_query is refused by policy."
            raise PolicyRefusedError(
                msg,
                rule_id=RULE_RESOURCE_REFUSED,
                payload=_refused_envelope(raw_path, msg, RULE_RESOURCE_REFUSED),
            )
        if decoded_seg in (".", DOT_SEGMENT) or "/" in decoded_seg or ";" in decoded_seg or ";" in raw_seg:
            raise PolicyRefusedError(
                f"Raw Kubernetes path traversal or parameter segment refused: {raw_path!r}",
                rule_id=RULE_PATH_REFUSED,
                payload=_refused_envelope(raw_path, "raw path traversal or parameter refused", RULE_PATH_REFUSED),
            )
        if decoded_seg != unquote(raw_seg):
            raise PolicyRefusedError(
                f"Raw Kubernetes path double percent-encoding refused: {raw_path!r}",
                rule_id=RULE_PATH_REFUSED,
                payload=_refused_envelope(raw_path, "raw path double-encoding refused", RULE_PATH_REFUSED),
            )

    decoded_path = unquote(path_only).rstrip("/")
    if not _RAW_COLLECTION_PATH_RE.fullmatch(decoded_path):
        raise PolicyRefusedError(
            f"Raw Kubernetes path must be a collection path (no subresources or single objects): {raw_path!r}",
            rule_id=RULE_PATH_REFUSED,
            payload=_refused_envelope(raw_path, "raw path is not an allowed collection path", RULE_PATH_REFUSED),
        )

    extra_query: list[tuple[str, str]] = []
    if parts.query:
        seen_keys: set[str] = set()
        for piece in re.split(r"[&;]", parts.query):
            if not piece:
                continue
            raw_k, _sep, raw_v = piece.partition("=")
            key, k_stable = _iteratively_unquote(raw_k.replace("+", " "))
            val = unquote_plus(raw_v)
            if not k_stable or key != unquote_plus(raw_k) or key not in ALLOWED_RAW_QUERY_KEYS:
                raise PolicyRefusedError(
                    f"Raw Kubernetes query key {key!r} is refused; allowed keys: {sorted(ALLOWED_RAW_QUERY_KEYS)}",
                    rule_id=RULE_PATH_REFUSED,
                    payload=_refused_envelope(raw_path, f"raw query key {key!r} refused", RULE_PATH_REFUSED),
                )
            if key in seen_keys:
                raise PolicyRefusedError(
                    f"Raw Kubernetes query key {key!r} must not be repeated",
                    rule_id=RULE_PATH_REFUSED,
                    payload=_refused_envelope(raw_path, f"repeated raw query key {key!r}", RULE_PATH_REFUSED),
                )
            seen_keys.add(key)
            if not _RAW_QUERY_VALUE_RE.fullmatch(val):
                raise PolicyRefusedError(
                    f"Raw Kubernetes query value for {key!r} contains disallowed characters",
                    rule_id=RULE_PATH_REFUSED,
                    payload=_refused_envelope(raw_path, f"invalid raw query value for {key!r}", RULE_PATH_REFUSED),
                )
            if key not in (LIMIT_QUERY_KEY, CONTINUE_QUERY_KEY):
                extra_query.append((key, val))
    return decoded_path, extra_query


def _validate_resource_name(resource: str, group: str | None, version: str | None, namespace: str | None) -> None:
    cleaned = resource.strip()
    if not cleaned:
        raise InvalidQueryError("--resource must be non-empty")
    if cleaned.startswith("/"):
        _validate_raw_path(cleaned)
        return
    if COMMA_SEPARATOR in cleaned:
        raise InvalidQueryError("Multi-kind comma-separated --resource values are not supported; query one kind per call")
    for part in cleaned.split("/"):
        if _is_blocked_resource_token(part):
            msg = "Reading Kubernetes secrets via fleet_query is refused by policy."
            raise PolicyRefusedError(msg, rule_id=RULE_RESOURCE_REFUSED, payload=_refused_envelope(cleaned, msg, RULE_RESOURCE_REFUSED))
    base_part = cleaned.split("/", 1)[0].lower()
    if not RESOURCE_NAME_PATTERN.fullmatch(base_part) or "/" in cleaned:
        raise InvalidQueryError(f"Invalid --resource {resource!r}: expected plural resource name or /api(s)/ raw path")
    if group and not API_SEGMENT_PATTERN.fullmatch(group.strip().lower()):
        raise InvalidQueryError(f"Invalid --group {group!r}")
    if version and not API_SEGMENT_PATTERN.fullmatch(version.strip().lower()):
        raise InvalidQueryError(f"Invalid --version {version!r}")
    if namespace and not NAMESPACE_PATTERN.fullmatch(namespace.strip()):
        raise InvalidQueryError(f"Invalid --namespace {namespace!r}")


def split_aware_csv(values: Sequence[str] | None) -> list[str]:
    """Split CSV items while ignoring commas inside quotes or square brackets."""
    items: list[str] = []
    if not values:
        return items
    for text in values:
        buf: list[str] = []
        quote_char: str | None = None
        bracket_depth = 0
        for ch in text:
            if quote_char is not None:
                buf.append(ch)
                if ch == quote_char:
                    quote_char = None
                continue
            if ch in ("'", '"'):
                quote_char = ch
                buf.append(ch)
            elif ch == "[":
                bracket_depth += 1
                buf.append(ch)
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
                buf.append(ch)
            elif ch == COMMA_SEPARATOR and bracket_depth == 0:
                token = "".join(buf).strip()
                if token:
                    items.append(token)
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            items.append(tail)
    return items


def parse_dot_path(path: str) -> tuple[Any, ...]:
    """Parse dot-path syntax supporting `[0]`, `[*]`, and quoted/bracketed map keys."""
    text = path.strip()
    if not text:
        raise InvalidQueryError("Empty dot-path expression")
    tokens: list[Any] = []
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch == DOT_SEPARATOR:
            idx += 1
            continue
        if ch == "[":
            close = text.find("]", idx + 1)
            if close == -1:
                raise InvalidQueryError(f"Unclosed '[' in path {path!r}")
            inner = text[idx + 1 : close].strip()
            if inner == "*":
                tokens.append("*")
            elif len(inner) >= MIN_QUOTED_LENGTH and inner[0] == inner[-1] and inner[0] in ("'", '"'):
                tokens.append(inner[1:-1])
            elif re.fullmatch(r"-?[0-9]+", inner):
                tokens.append(int(inner))
            elif inner:
                tokens.append(inner)
            else:
                raise InvalidQueryError(f"Empty '[]' in path {path!r}")
            idx = close + 1
            continue
        if ch in ("'", '"'):
            close = text.find(ch, idx + 1)
            if close == -1:
                raise InvalidQueryError(f"Unclosed quote in path {path!r}")
            tokens.append(text[idx + 1 : close])
            idx = close + 1
            continue
        start = idx
        while idx < length and text[idx] not in (DOT_SEPARATOR, "[", "'", '"'):
            idx += 1
        segment = text[start:idx]
        if segment:
            tokens.append(segment)
    if not tokens:
        raise InvalidQueryError(f"Empty dot-path expression: {path!r}")
    return tuple(tokens)


def extract_path(obj: Any, tokens: Sequence[Any]) -> tuple[bool, Any, bool]:
    """Resolve parsed *tokens* against *obj*.

    Returns `(found, value, is_wildcard)`. When `is_wildcard` is True, `value` is a
    flat list of every resolved leaf value (possibly empty, in which case `found` is False).
    """
    current: Any = obj
    for pos, token in enumerate(tokens):
        if token == "*":
            if not isinstance(current, list):
                return False, [], True
            rest = tokens[pos + 1 :]
            collected: list[Any] = []
            for element in current:
                if not rest:
                    collected.append(element)
                else:
                    ok, sub_val, sub_wild = extract_path(element, rest)
                    if ok:
                        if sub_wild and isinstance(sub_val, list):
                            collected.extend(sub_val)
                        else:
                            collected.append(sub_val)
            return bool(collected), collected, True
        if isinstance(token, int) or (isinstance(current, list) and isinstance(token, str) and re.fullmatch(r"-?[0-9]+", token)):
            if not isinstance(current, list):
                return False, None, False
            idx = token if isinstance(token, int) else int(token)
            if idx < -len(current) or idx >= len(current):
                return False, None, False
            current = current[idx]
        else:
            if not isinstance(current, dict):
                return False, None, False
            if token in current and pos + 1 == len(tokens):
                return True, current[token], False
            if token in current:
                ok, sub_val, sub_wild = extract_path(current[token], tokens[pos + 1 :])
                if ok:
                    return True, sub_val, sub_wild
            if isinstance(token, str):
                for end in range(len(tokens), pos + 1, -1):
                    span = tokens[pos:end]
                    if all(isinstance(part, str) and part != "*" for part in span):
                        joined = DOT_SEPARATOR.join(span)
                        if joined in current:
                            ok, sub_val, sub_wild = extract_path(current[joined], tokens[end:])
                            if ok:
                                return True, sub_val, sub_wild
            return False, None, False
    return True, current, False


def _strip_quotes(text: str) -> str:
    stripped = text.strip()
    if len(stripped) >= MIN_QUOTED_LENGTH and stripped[0] == stripped[-1] and stripped[0] in ("'", '"'):
        return stripped[1:-1]
    return stripped


def _parse_scalar_literal(text: str) -> Any:
    stripped = text.strip()
    if len(stripped) >= MIN_QUOTED_LENGTH and stripped[0] == stripped[-1] and stripped[0] in ("'", '"'):
        return stripped[1:-1]
    lowered = stripped.lower()
    if lowered == TRUE_LITERAL:
        return True
    if lowered == FALSE_LITERAL:
        return False
    if lowered in NULL_LITERALS:
        return None
    try:
        return int(stripped)
    except ValueError:
        pass
    try:
        return float(stripped)
    except ValueError:
        return stripped


def _parse_list_literal(text: str) -> list[Any]:
    stripped = text.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return parsed
        except ValueError:
            stripped = stripped[1:-1]
    return [_parse_scalar_literal(part) for part in split_aware_csv([stripped])]


def parse_fields(raw_fields: Sequence[str] | None) -> list[FieldSpec]:
    """Parse `--fields k=a.b.c` specifications into `FieldSpec` objects."""
    specs: list[FieldSpec] = []
    for entry in split_aware_csv(raw_fields):
        if KEY_VALUE_SEPARATOR in entry:
            alias, expr = entry.split(KEY_VALUE_SEPARATOR, 1)
            alias = alias.strip()
            expr = expr.strip()
        else:
            alias = entry.strip()
            expr = alias
        if not alias or not expr:
            raise InvalidQueryError(f"Invalid --fields specification {entry!r}")
        specs.append(FieldSpec(alias=alias, path=expr, tokens=parse_dot_path(expr)))
    return specs


def _make_predicate(path: str, operator: str, raw_value: str) -> Predicate:
    tokens = parse_dot_path(path)
    if operator in (OP_EXISTS, OP_NOT_EXISTS):
        return Predicate(path=path, tokens=tokens, operator=operator, raw_value="", scalar_value=None, list_value=(), needle="")
    if operator in (OP_IN, OP_NOT_IN):
        return Predicate(
            path=path,
            tokens=tokens,
            operator=operator,
            raw_value=raw_value,
            scalar_value=None,
            list_value=tuple(_parse_list_literal(raw_value)),
            needle="",
        )
    if operator == OP_CONTAINS:
        return Predicate(
            path=path,
            tokens=tokens,
            operator=operator,
            raw_value=raw_value,
            scalar_value=_parse_scalar_literal(raw_value),
            list_value=(),
            needle=_strip_quotes(raw_value),
        )
    return Predicate(
        path=path,
        tokens=tokens,
        operator=operator,
        raw_value=raw_value,
        scalar_value=_parse_scalar_literal(raw_value),
        list_value=(),
        needle="",
    )


def parse_predicates(raw_where: Sequence[str] | None) -> list[Predicate]:
    """Parse `--where` filter clauses."""
    predicates: list[Predicate] = []
    for raw in raw_where or ():
        clause = raw.strip()
        if not clause:
            continue
        match = UNARY_PREFIX_RE.fullmatch(clause)
        if match:
            op = match.group(1)
            path = (match.group(2) or match.group(3) or "").strip()
            predicates.append(_make_predicate(path, op, ""))
            continue
        match = UNARY_SUFFIX_RE.fullmatch(clause)
        if match:
            path = match.group(1).strip()
            op = match.group(2)
            predicates.append(_make_predicate(path, op, ""))
            continue
        match = CMP_OP_RE.fullmatch(clause)
        if match:
            path = match.group(1).strip()
            op = match.group(2)
            val = match.group(3).strip()
            predicates.append(_make_predicate(path, op, val))
            continue
        match = WORD_OP_RE.fullmatch(clause)
        if match:
            path = match.group(1).strip()
            op = match.group(2)
            val = match.group(3).strip()
            predicates.append(_make_predicate(path, op, val))
            continue
        raise InvalidQueryError(f"Invalid --where predicate {raw!r}")
    return predicates


def _to_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _values_equal(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is right
    if isinstance(left, bool) or isinstance(right, bool):
        if isinstance(left, bool) and isinstance(right, bool):
            return left is right
        return str(left).lower() == str(right).lower()
    left_num = _to_number(left)
    right_num = _to_number(right)
    if left_num is not None and right_num is not None:
        return left_num == right_num
    return str(left) == str(right)


def _compare_single(left: Any, operator: str, raw_value: str) -> bool:
    if operator == OP_EQ:
        return _values_equal(left, _parse_scalar_literal(raw_value))
    if operator == OP_NE:
        return not _values_equal(left, _parse_scalar_literal(raw_value))
    if operator in (OP_GT, OP_GE, OP_LT, OP_LE):
        if left is None:
            return False
        right = _parse_scalar_literal(raw_value)
        left_num = _to_number(left)
        right_num = _to_number(right)
        if left_num is not None and right_num is not None:
            cmp_left: Any = left_num
            cmp_right: Any = right_num
        else:
            cmp_left = str(left)
            cmp_right = str(right)
        if operator == OP_GT:
            return bool(cmp_left > cmp_right)
        if operator == OP_GE:
            return bool(cmp_left >= cmp_right)
        if operator == OP_LT:
            return bool(cmp_left < cmp_right)
        return bool(cmp_left <= cmp_right)
    if operator == OP_IN:
        return any(_values_equal(left, candidate) for candidate in _parse_list_literal(raw_value))
    if operator == OP_NOT_IN:
        return not any(_values_equal(left, candidate) for candidate in _parse_list_literal(raw_value))
    if operator == OP_CONTAINS:
        if left is None:
            return False
        needle = _strip_quotes(raw_value)
        if isinstance(left, (list, tuple, set)):
            return any(_values_equal(elem, _parse_scalar_literal(raw_value)) for elem in left)
        if isinstance(left, dict):
            return needle in left
        return needle in str(left)
    return False


def _compare_predicate_single(left: Any, predicate: Predicate) -> bool:
    operator = predicate.operator
    if operator == OP_EQ:
        return _values_equal(left, predicate.scalar_value)
    if operator == OP_NE:
        return not _values_equal(left, predicate.scalar_value)
    if operator in (OP_GT, OP_GE, OP_LT, OP_LE):
        if left is None:
            return False
        right = predicate.scalar_value
        left_num = _to_number(left)
        right_num = _to_number(right)
        if left_num is not None and right_num is not None:
            cmp_left: Any = left_num
            cmp_right: Any = right_num
        else:
            cmp_left = str(left)
            cmp_right = str(right)
        if operator == OP_GT:
            return bool(cmp_left > cmp_right)
        if operator == OP_GE:
            return bool(cmp_left >= cmp_right)
        if operator == OP_LT:
            return bool(cmp_left < cmp_right)
        return bool(cmp_left <= cmp_right)
    if operator == OP_IN:
        return any(_values_equal(left, candidate) for candidate in predicate.list_value)
    if operator == OP_NOT_IN:
        return not any(_values_equal(left, candidate) for candidate in predicate.list_value)
    if operator == OP_CONTAINS:
        if left is None:
            return False
        if isinstance(left, (list, tuple, set)):
            return any(_values_equal(elem, predicate.scalar_value) for elem in left)
        if isinstance(left, dict):
            return predicate.needle in left
        return predicate.needle in str(left)
    return False


def evaluate_predicate(
    predicate: Predicate,
    item: dict[str, Any],
    projected_row: dict[str, Any],
) -> bool:
    """Evaluate one predicate against a raw object (falling back to projected alias)."""
    found, value, is_wild = extract_path(item, predicate.tokens)
    if not found and not is_wild and predicate.path in projected_row:
        found = True
        value = projected_row[predicate.path]
    if predicate.operator == OP_EXISTS:
        return found and (value is not None) and (not is_wild or len(value) > 0)
    if predicate.operator == OP_NOT_EXISTS:
        return (not found) or (value is None) or (is_wild and len(value) == 0)
    if is_wild:
        values = value if isinstance(value, list) else []
        if predicate.operator in (OP_NE, OP_NOT_IN):
            return all(_compare_predicate_single(elem, predicate) for elem in values)
        return any(_compare_predicate_single(elem, predicate) for elem in values)
    if not found:
        return predicate.operator == OP_NE and predicate.scalar_value is not None
    return _compare_predicate_single(value, predicate)


def _augment_item(item: dict[str, Any], target: ClusterTarget, default_kind: str) -> dict[str, Any]:
    enriched = dict(item)
    if default_kind and "kind" not in enriched:
        enriched["kind"] = default_kind
    enriched["_cluster"] = target.canonical_ref
    enriched["_context"] = target.context
    enriched["_project"] = target.project
    enriched["_location"] = target.location
    return enriched


def _project_row(item: dict[str, Any], target: ClusterTarget, fields: Sequence[FieldSpec]) -> dict[str, Any]:
    if not fields:
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        row: dict[str, Any] = {
            CLUSTER_FIELD_KEY: target.context,
            "name": metadata.get("name"),
        }
        if metadata.get("namespace") is not None:
            row["namespace"] = metadata.get("namespace")
        if item.get("kind") is not None:
            row["kind"] = item.get("kind")
        if metadata.get("creationTimestamp") is not None:
            row["creationTimestamp"] = metadata.get("creationTimestamp")
        if metadata.get("labels") is not None:
            row["labels"] = metadata.get("labels")
        return row

    row = {}
    has_cluster = False
    for spec in fields:
        if spec.alias == CLUSTER_FIELD_KEY:
            has_cluster = True
        found, value, is_wild = extract_path(item, spec.tokens)
        row[spec.alias] = value if (found or is_wild) else None
    if not has_cluster:
        row = {CLUSTER_FIELD_KEY: target.context, **row}
    return row


def _discover_resource_via_kubectl(
    target: ClusterTarget,
    resource: str,
    timeout_seconds: float,
    runner: CommandRunner,
) -> tuple[ResourceSpec | None, CommandReceipt, str]:
    argv = [KUBECTL_BIN, f"--context={target.context}", KUBECTL_API_RESOURCES, KUBECTL_NO_HEADERS]
    exit_code, stdout, stderr, duration_ms = runner(argv, timeout_seconds)
    receipt = CommandReceipt.capture(
        command=shlex.join(argv),
        exit_code=exit_code,
        output=stdout,
        duration_ms=duration_ms,
    )
    if exit_code != EXIT_OK:
        return None, receipt, truncate_text(stderr.decode(UTF8_ENCODING, errors="replace"))
    wanted = resource.strip().lower()
    wanted_name, wanted_qual = wanted.split(DOT_SEPARATOR, 1) if DOT_SEPARATOR in wanted else (wanted, "")
    for line in stdout.decode(UTF8_ENCODING, errors="replace").splitlines():
        cols = line.split()
        if len(cols) < API_RESOURCES_MIN_COLUMNS:
            continue
        plural = cols[0].lower()
        kind = cols[-1].lower()
        namespaced = cols[-2].lower() == TRUE_LITERAL
        api_version = cols[-3]
        shortnames = cols[1].lower().split(COMMA_SEPARATOR) if len(cols) >= API_RESOURCES_SHORTNAME_COLUMNS else []
        if wanted_name in (plural, kind) or wanted_name in shortnames:
            if "/" in api_version:
                group, version = api_version.split("/", 1)
            else:
                group, version = "", api_version
            if wanted_qual and wanted_qual not in (group.lower(), f"{version}.{group}".lower()):
                continue
            return ResourceSpec(plural=plural, group=group, version=version, namespaced=namespaced, kind=kind), receipt, ""
    return None, receipt, f"Resource {resource!r} not found via kubectl api-resources"


def _build_collection_path(spec: ResourceSpec, namespace: str | None) -> str:
    if spec.group:
        prefix = f"{RAW_API_GROUP_PREFIX}{spec.group}/{spec.version}"
    else:
        prefix = f"{RAW_API_CORE_PREFIX}{spec.version}"
    if namespace and spec.namespaced:
        return f"{prefix}/{NAMESPACES_SEGMENT}/{quote(namespace, safe='')}/{spec.plural}"
    return f"{prefix}/{spec.plural}"


def _build_chunked_get_argv(
    context: str,
    request_timeout: int,
    spec: ResourceSpec,
    namespace: str | None,
    label_selector: str | None,
    field_selector: str | None,
    resource_version: str,
    page_size: int,
) -> list[str]:
    """Build a chunked `kubectl get -o json` command for kinds blocked from `--raw`."""
    resource_arg = f"{spec.plural}.{spec.group}" if spec.group else spec.plural
    argv = [
        KUBECTL_BIN,
        f"--context={context}",
        f"--request-timeout={request_timeout}s",
        KUBECTL_GET,
        resource_arg,
    ]
    if spec.namespaced:
        if namespace:
            argv.extend([KUBECTL_NAMESPACE_FLAG, namespace])
        else:
            argv.append(KUBECTL_ALL_NAMESPACES_FLAG)
    if label_selector:
        argv.append(f"--selector={label_selector}")
    if field_selector:
        argv.append(f"--field-selector={field_selector}")
    if resource_version:
        argv.append(f"--resource-version={resource_version}")
    argv.extend([f"{KUBECTL_CHUNK_SIZE_FLAG}={page_size}", KUBECTL_OUTPUT_FLAG, KUBECTL_OUTPUT_JSON])
    return argv


def _raw_path_allowed_by_policy(raw_url: str) -> bool:
    """Return True when `command_policy` is absent or admits `kubectl get --raw <raw_url>`."""
    try:
        import command_policy
    except ImportError:
        return True
    decision = command_policy.evaluate([KUBECTL_BIN, KUBECTL_GET, KUBECTL_RAW, raw_url])
    return bool(decision.allowed)


def _group_label(value: Any) -> str:
    if value is None:
        return NONE_GROUP_LABEL
    if isinstance(value, (list, dict)):
        return json.dumps(value, sort_keys=True)
    return str(value)


@dataclass
class _ClusterOutcome:
    target: ClusterTarget
    succeeded: bool
    scanned: int
    matched: int
    truncated: bool
    rows: list[dict[str, Any]]
    group_counts: dict[str, int]
    receipts: list[CommandReceipt]
    error: str = ""
    row_limit_reached: bool = False
    deferred: bool = False
    from_cache: bool = False


class _CircuitBreaker:
    """Tracks consecutive broker/API pressure (429/busy) responses across worker threads."""

    def __init__(self, threshold: int = CIRCUIT_BREAKER_THRESHOLD) -> None:
        self._threshold = max(1, int(threshold))
        self._lock = threading.Lock()
        self._consecutive = 0
        self._tripped = threading.Event()

    def is_tripped(self) -> bool:
        return self._tripped.is_set()

    def record_ok(self) -> None:
        with self._lock:
            self._consecutive = 0

    def record_pressure(self) -> bool:
        with self._lock:
            self._consecutive += 1
            if self._consecutive >= self._threshold:
                self._tripped.set()
                return True
            return False


class _SharedResourceDiscovery:
    """Coalesces and caches `kubectl api-resources` lookups per resource within a sweep and in `FileTTLCache`."""

    def __init__(self, cache: FileTTLCache | None) -> None:
        self._cache = cache
        self._guard = threading.Lock()
        self._mem: dict[str, ResourceSpec] = {}
        self._inflight: dict[str, threading.Lock] = {}

    def _key_lock(self, resource: str) -> threading.Lock:
        with self._guard:
            lock = self._inflight.get(resource)
            if lock is None:
                lock = threading.Lock()
                self._inflight[resource] = lock
            return lock

    def resolve(
        self,
        target: ClusterTarget,
        resource: str,
        timeout_seconds: float,
        runner: CommandRunner,
    ) -> tuple[ResourceSpec | None, CommandReceipt | None, str, bool]:
        with self._guard:
            cached_mem = self._mem.get(resource)
        if cached_mem is not None:
            return cached_mem, None, "", True

        key_lock = self._key_lock(resource)
        with key_lock:
            with self._guard:
                cached_mem = self._mem.get(resource)
            if cached_mem is not None:
                return cached_mem, None, "", True

            if self._cache is not None and self._cache.enabled:
                ckey = self._cache.make_key(CACHE_NAMESPACE_API_RESOURCE, {"resource": resource})
                hit, raw = self._cache.get(ckey, ttl_seconds=API_RESOURCE_CACHE_TTL_SECONDS)
                if hit and isinstance(raw, Mapping):
                    plural = raw.get("plural")
                    version = raw.get("version")
                    if isinstance(plural, str) and plural and isinstance(version, str) and version:
                        spec = ResourceSpec(
                            plural=plural,
                            group=str(raw.get("group") or ""),
                            version=version,
                            namespaced=bool(raw.get("namespaced", False)),
                            kind=str(raw.get("kind") or ""),
                        )
                        if not _is_blocked_resource_spec(spec):
                            with self._guard:
                                self._mem[resource] = spec
                            return spec, None, "", True

            discovered, receipt, err = _discover_resource_via_kubectl(target, resource, timeout_seconds, runner)
            if discovered is not None and not _is_blocked_resource_spec(discovered):
                with self._guard:
                    self._mem[resource] = discovered
                if self._cache is not None and self._cache.enabled:
                    ckey = self._cache.make_key(CACHE_NAMESPACE_API_RESOURCE, {"resource": resource})
                    self._cache.set(
                        ckey,
                        {
                            "plural": discovered.plural,
                            "group": discovered.group,
                            "version": discovered.version,
                            "namespaced": discovered.namespaced,
                            "kind": discovered.kind,
                        },
                        ttl_seconds=API_RESOURCE_CACHE_TTL_SECONDS,
                    )
            return discovered, receipt, err, False


def _backoff_delay(attempt: int) -> float:
    if attempt < len(RETRY_BACKOFF_SECONDS):
        base = RETRY_BACKOFF_SECONDS[attempt]
    else:
        base = RETRY_BACKOFF_SECONDS[-1] * (2 ** (attempt - len(RETRY_BACKOFF_SECONDS) + 1))
    return base * random.uniform(0.75, 1.25)


def _sleep_until_or_deadline(
    delay: float,
    deadline: float | None,
    clock: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> bool:
    """Sleep up to *delay* seconds without exceeding *deadline*. Returns False if deadline expired."""
    if deadline is None:
        sleep_fn(delay)
        return True
    remaining = deadline - clock()
    if remaining <= 0:
        return False
    sleep_fn(min(delay, remaining))
    return clock() < deadline


def _query_one_cluster(
    target: ClusterTarget,
    *,
    resource: str,
    group: str | None,
    version: str | None,
    namespace: str | None,
    label_selector: str | None,
    field_selector: str | None = None,
    resource_version: str | None = None,
    fields: Sequence[FieldSpec],
    predicates: Sequence[Predicate],
    group_by: str | None,
    group_by_tokens: tuple[Any, ...] | None,
    limit: int | None,
    row_cap: int | None = None,
    collect_rows: bool = True,
    stop_early_on_limit: bool = True,
    page_size: int,
    timeout_seconds: float,
    runner: CommandRunner,
    max_retries: int = DEFAULT_MAX_RETRIES,
    deadline: float | None = None,
    circuit: _CircuitBreaker | None = None,
    resource_discovery: _SharedResourceDiscovery | None = None,
    prefer_broker_policy: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> _ClusterOutcome:
    if circuit is not None and circuit.is_tripped():
        return _ClusterOutcome(target, False, 0, 0, False, [], {}, [], "deferred: circuit breaker open", deferred=True)
    if deadline is not None and clock() >= deadline:
        return _ClusterOutcome(target, False, 0, 0, False, [], {}, [], "deferred: total timeout reached", deferred=True)

    receipts: list[CommandReceipt] = []
    extra_params: list[tuple[str, str]] = []
    spec_from_shared_cache = False
    lowered = resource.strip().lower()
    resolved_spec: ResourceSpec | None = None

    def _effective_timeout() -> float | None:
        if deadline is None:
            return timeout_seconds
        rem = deadline - clock()
        if rem <= 0:
            return None
        return min(timeout_seconds, max(0.05, rem))

    if resource.startswith("/"):
        base_path, extra_params = _validate_raw_path(resource)
    else:
        if group is not None or version is not None:
            resolved_group = (group or "").strip().lower()
            resolved_version = (version or CORE_API_VERSION).strip().lower()
            spec = ResourceSpec(
                plural=lowered,
                group=resolved_group,
                version=resolved_version,
                namespaced=bool(namespace),
            )
        elif lowered in KNOWN_RESOURCES:
            spec = KNOWN_RESOURCES[lowered]
        elif (
            DOT_SEPARATOR in lowered
            and lowered.split(DOT_SEPARATOR, 1)[0] in KNOWN_RESOURCES
            and KNOWN_RESOURCES[lowered.split(DOT_SEPARATOR, 1)[0]].group == lowered.split(DOT_SEPARATOR, 1)[1]
        ):
            spec = KNOWN_RESOURCES[lowered.split(DOT_SEPARATOR, 1)[0]]
        else:
            eff_to = _effective_timeout()
            if eff_to is None:
                return _ClusterOutcome(
                    target, False, 0, 0, False, [], {}, receipts, "deferred: total timeout reached", deferred=True
                )
            if resource_discovery is not None:
                discovered, disc_receipt, disc_err, spec_from_shared_cache = resource_discovery.resolve(
                    target, lowered, eff_to, runner
                )
            else:
                discovered, disc_receipt, disc_err = _discover_resource_via_kubectl(target, lowered, eff_to, runner)
            if disc_receipt is not None:
                receipts.append(disc_receipt)
            if discovered is None:
                return _ClusterOutcome(target, False, 0, 0, False, [], {}, receipts, disc_err)
            spec = discovered
        if _is_blocked_resource_spec(spec):
            return _ClusterOutcome(
                target,
                False,
                0,
                0,
                False,
                [],
                {},
                receipts,
                "Reading Kubernetes secrets via fleet_query is refused by policy.",
            )
        resolved_spec = spec
        base_path = _build_collection_path(spec, namespace)

    if label_selector:
        extra_params = [pair for pair in extra_params if pair[0] != LABEL_SELECTOR_QUERY_KEY]
        extra_params.append((LABEL_SELECTOR_QUERY_KEY, label_selector))
    if field_selector:
        extra_params = [pair for pair in extra_params if pair[0] != FIELD_SELECTOR_QUERY_KEY]
        extra_params.append((FIELD_SELECTOR_QUERY_KEY, field_selector))

    cleaned_rv = str(resource_version).strip() if resource_version is not None and str(resource_version).strip() else ""
    if cleaned_rv:
        extra_params = [pair for pair in extra_params if pair[0] != RESOURCE_VERSION_QUERY_KEY]

    effective_row_cap = 0 if not collect_rows else (row_cap if row_cap is not None else limit)
    gone_restarts = 0
    retried_local_discovery = False
    use_chunked_get = (
        prefer_broker_policy
        and not resource.startswith("/")
        and resolved_spec is not None
        and not _raw_path_allowed_by_policy(f"{base_path}?limit={page_size}")
    )

    while True:
        cont_token = ""
        scanned = 0
        matched = 0
        api_truncated = False
        row_limit_reached = False
        rows: list[dict[str, Any]] = []
        group_counts: dict[str, int] = {}
        restart_loop = False

        for page_index in range(MAX_PAGES_PER_CLUSTER):
            if circuit is not None and circuit.is_tripped():
                return _ClusterOutcome(
                    target, False, scanned, matched, True, rows, group_counts, receipts,
                    "deferred: circuit breaker open", row_limit_reached=row_limit_reached, deferred=True,
                )
            eff_to = _effective_timeout()
            if eff_to is None:
                return _ClusterOutcome(
                    target, False, scanned, matched, True, rows, group_counts, receipts,
                    "deferred: total timeout reached", row_limit_reached=row_limit_reached, deferred=True,
                )

            request_timeout = max(MIN_REQUEST_TIMEOUT_SECONDS, int(eff_to))
            if use_chunked_get and resolved_spec is not None:
                argv = _build_chunked_get_argv(
                    target.context,
                    request_timeout,
                    resolved_spec,
                    namespace,
                    label_selector,
                    field_selector,
                    cleaned_rv,
                    page_size,
                )
            else:
                page_params = list(extra_params)
                if cont_token:
                    page_params.append((CONTINUE_QUERY_KEY, cont_token))
                elif cleaned_rv:
                    page_params.append((RESOURCE_VERSION_QUERY_KEY, cleaned_rv))
                encoded_tail = urlencode(page_params)
                raw_url = f"{base_path}?limit={page_size}" + (f"&{encoded_tail}" if encoded_tail else "")
                argv = [
                    KUBECTL_BIN,
                    f"--context={target.context}",
                    f"--request-timeout={request_timeout}s",
                    KUBECTL_GET,
                    KUBECTL_RAW,
                    raw_url,
                ]

            exit_code = 1
            stdout = b""
            stderr = b""
            err_text = ""
            page_ok = False
            for retry_idx in range(max_retries + 1):
                eff_to = _effective_timeout()
                if eff_to is None:
                    return _ClusterOutcome(
                        target, False, scanned, matched, True, rows, group_counts, receipts,
                        "deferred: total timeout reached", row_limit_reached=row_limit_reached, deferred=True,
                    )
                exit_code, stdout, stderr, duration_ms = runner(argv, eff_to)
                receipts.append(
                    CommandReceipt.capture(
                        command=shlex.join(argv),
                        exit_code=exit_code,
                        # Wait for the page to parse and pass both kind checks.
                        output=None,
                        duration_ms=duration_ms,
                    )
                )
                if exit_code == EXIT_OK:
                    if circuit is not None:
                        circuit.record_ok()
                    page_ok = True
                    break

                err_text = stderr.decode(UTF8_ENCODING, errors="replace")
                if GONE_ERROR_RE.search(err_text):
                    if gone_restarts < max_retries:
                        gone_restarts += 1
                        if not _sleep_until_or_deadline(_backoff_delay(gone_restarts - 1), deadline, clock, sleep_fn):
                            return _ClusterOutcome(
                                target, False, scanned, matched, True, rows, group_counts, receipts,
                                "deferred: total timeout reached", row_limit_reached=row_limit_reached, deferred=True,
                            )
                        restart_loop = True
                    break

                is_pressure = bool(PRESSURE_ERROR_RE.search(err_text))
                if is_pressure and circuit is not None:
                    if circuit.record_pressure():
                        break

                is_transient = is_pressure or bool(TRANSIENT_ERROR_RE.search(err_text))
                if is_transient and retry_idx < max_retries:
                    if circuit is not None and circuit.is_tripped():
                        break
                    if not _sleep_until_or_deadline(_backoff_delay(retry_idx), deadline, clock, sleep_fn):
                        return _ClusterOutcome(
                            target, False, scanned, matched, True, rows, group_counts, receipts,
                            "deferred: total timeout reached", row_limit_reached=row_limit_reached, deferred=True,
                        )
                    continue
                break

            if restart_loop:
                break

            if not page_ok:
                if (
                    page_index == 0
                    and not cont_token
                    and not use_chunked_get
                    and not resource.startswith("/")
                    and resolved_spec is not None
                    and not _is_blocked_resource_spec(resolved_spec)
                    and RAW_PATH_REFUSED_ERROR_RE.search(err_text)
                ):
                    # Broker refused `--raw` for this collection (kubernetes.raw-path);
                    # fall back once to chunked `kubectl get -o json` (secrets stay blocked).
                    use_chunked_get = True
                    restart_loop = True
                    break
                if (
                    page_index == 0
                    and not cont_token
                    and spec_from_shared_cache
                    and not retried_local_discovery
                    and not resource.startswith("/")
                    and NOT_FOUND_ERROR_RE.search(err_text)
                ):
                    eff_to = _effective_timeout()
                    if eff_to is not None:
                        local_spec, local_rec, _local_err = _discover_resource_via_kubectl(
                            target, lowered, eff_to, runner
                        )
                        receipts.append(local_rec)
                        retried_local_discovery = True
                        spec_from_shared_cache = False
                        if local_spec is not None and _is_blocked_resource_spec(local_spec):
                            return _ClusterOutcome(
                                target,
                                False,
                                0,
                                0,
                                False,
                                [],
                                {},
                                receipts,
                                "Reading Kubernetes secrets via fleet_query is refused by policy.",
                            )
                        if local_spec is not None and local_spec != resolved_spec:
                            resolved_spec = local_spec
                            base_path = _build_collection_path(local_spec, namespace)
                            use_chunked_get = (
                                prefer_broker_policy
                                and not _raw_path_allowed_by_policy(f"{base_path}?limit={page_size}")
                            )
                            restart_loop = True
                            break
                err_msg = truncate_text(err_text) or f"kubectl exited {exit_code}"
                return _ClusterOutcome(
                    target, False, scanned, matched, api_truncated, rows, group_counts, receipts,
                    err_msg, row_limit_reached=row_limit_reached,
                )

            try:
                payload = json.loads(stdout.decode(UTF8_ENCODING))
            except ValueError as exc:
                return _ClusterOutcome(
                    target,
                    False,
                    scanned,
                    matched,
                    api_truncated,
                    rows,
                    group_counts,
                    receipts,
                    f"Invalid JSON response from cluster: {exc}",
                    row_limit_reached=row_limit_reached,
                )
            if not isinstance(payload, dict):
                return _ClusterOutcome(
                    target, False, scanned, matched, api_truncated, rows, group_counts, receipts,
                    "Unexpected non-object JSON", row_limit_reached=row_limit_reached,
                )

            payload_kind = str(payload.get("kind", ""))
            if payload_kind.lower() in BLOCKED_KIND_NAMES:
                return _ClusterOutcome(
                    target,
                    False,
                    scanned,
                    matched,
                    api_truncated,
                    rows,
                    group_counts,
                    receipts,
                    "Reading Kubernetes secrets via fleet_query is refused by policy.",
                    row_limit_reached=row_limit_reached,
                )

            raw_items = payload.get("items")
            if isinstance(raw_items, list):
                default_kind = (
                    payload_kind[: -len(LIST_KIND_SUFFIX)] if payload_kind.endswith(LIST_KIND_SUFFIX) else ""
                )
                page_items = raw_items
                meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
                cont_token = str(meta.get(CONTINUE_QUERY_KEY) or "")
            else:
                default_kind = payload_kind
                page_items = [payload]
                cont_token = ""

            for raw_item in page_items:
                if isinstance(raw_item, dict) and str(raw_item.get("kind", "")).strip().lower() in BLOCKED_KIND_NAMES:
                    return _ClusterOutcome(
                        target,
                        False,
                        0,
                        0,
                        api_truncated,
                        [],
                        {},
                        receipts,
                        "Reading Kubernetes secrets via fleet_query is refused by policy.",
                        row_limit_reached=False,
                    )

            # The final attempt succeeded. Hash its original bytes, not the
            # projected rows, limited sample or any failed attempt's prefix.
            receipts[-1] = replace(receipts[-1], stdout_sha256=sha256_hex(stdout))
            for raw_item in page_items:
                if not isinstance(raw_item, dict):
                    continue
                scanned += 1
                enriched = _augment_item(raw_item, target, default_kind)
                row = _project_row(enriched, target, fields)
                if predicates and not all(evaluate_predicate(pred, enriched, row) for pred in predicates):
                    continue
                matched += 1
                if group_by is not None:
                    if group_by in row:
                        g_val = row[group_by]
                    elif group_by_tokens is not None:
                        g_found, g_extracted, _ = extract_path(enriched, group_by_tokens)
                        g_val = g_extracted if g_found else None
                    else:
                        g_val = None
                    label = _group_label(g_val)
                    group_counts[label] = group_counts.get(label, 0) + 1
                if collect_rows:
                    if effective_row_cap is None or len(rows) < effective_row_cap:
                        rows.append(row)
                    else:
                        row_limit_reached = True

            if not cont_token:
                break
            if (
                collect_rows
                and stop_early_on_limit
                and effective_row_cap is not None
                and group_by is None
                and len(rows) >= effective_row_cap
            ):
                api_truncated = True
                break
            if page_index == MAX_PAGES_PER_CLUSTER - 1:
                api_truncated = True

        if not restart_loop:
            return _ClusterOutcome(
                target, True, scanned, matched, api_truncated, rows, group_counts, receipts,
                row_limit_reached=row_limit_reached,
            )


def _serialize_cluster_outcome(outcome: _ClusterOutcome, *, include_rows: bool) -> dict[str, Any]:
    return {
        "scanned": outcome.scanned,
        "matched": outcome.matched,
        "api_truncated": outcome.truncated,
        "row_limit_reached": outcome.row_limit_reached,
        "rows": outcome.rows if include_rows else [],
        "group_counts": outcome.group_counts,
        "receipts": [r.to_dict() for r in outcome.receipts],
    }


def _deserialize_cluster_outcome(
    target: ClusterTarget,
    raw: Any,
    *,
    collect_rows: bool,
    effective_row_cap: int | None,
) -> _ClusterOutcome | None:
    if not isinstance(raw, Mapping):
        return None
    raw_rows = raw.get("rows")
    raw_groups = raw.get("group_counts")
    raw_receipts = raw.get("receipts")
    if not (isinstance(raw_rows, list) and isinstance(raw_groups, Mapping) and isinstance(raw_receipts, list)):
        return None
    receipts: list[CommandReceipt] = []
    for rec in raw_receipts:
        if not isinstance(rec, Mapping):
            return None
        try:
            receipts.append(
                CommandReceipt(
                    command=str(rec["command"]),
                    exit_code=int(rec["exit_code"]),
                    stdout_sha256=str(rec["stdout_sha256"]),
                    duration_ms=int(rec["duration_ms"]),
                    timestamp=rec.get("timestamp", ""),
                )
            )
        except (KeyError, TypeError, ValueError):
            return None
    row_limit_reached = bool(raw.get("row_limit_reached", False))
    if not collect_rows:
        rows: list[dict[str, Any]] = []
    elif effective_row_cap is not None and len(raw_rows) > effective_row_cap:
        rows = list(raw_rows[:effective_row_cap])
        row_limit_reached = True
    else:
        rows = list(raw_rows)
    try:
        scanned = int(raw["scanned"])
        matched = int(raw["matched"])
        group_counts = {str(k): int(v) for k, v in raw_groups.items()}
    except (KeyError, TypeError, ValueError):
        return None
    return _ClusterOutcome(
        target=target,
        succeeded=True,
        scanned=scanned,
        matched=matched,
        truncated=bool(raw.get("api_truncated", False)),
        rows=rows,
        group_counts=group_counts,
        receipts=receipts,
        row_limit_reached=row_limit_reached,
        from_cache=True,
    )


def _sample_balanced_rows(
    targets: Sequence[ClusterTarget],
    outcomes: Mapping[str, _ClusterOutcome],
    sample_count: int,
) -> list[dict[str, Any]]:
    """Deterministically round-robin sample up to *sample_count* rows across matching clusters."""
    if sample_count <= 0:
        return []
    buckets: list[list[dict[str, Any]]] = []
    for target in sorted(targets, key=lambda t: t.context):
        outcome = outcomes[target.context]
        if outcome.succeeded and outcome.rows:
            buckets.append(outcome.rows)
    if not buckets:
        return []
    sampled: list[dict[str, Any]] = []
    idx = 0
    while len(sampled) < sample_count:
        added_any = False
        for bucket in buckets:
            if idx < len(bucket):
                sampled.append(bucket[idx])
                added_any = True
                if len(sampled) >= sample_count:
                    break
        if not added_any:
            break
        idx += 1
    return sampled


def query_k8s(
    *,
    resource: str,
    group: str | None = None,
    version: str | None = None,
    clusters: Sequence[str] | None = None,
    contexts: Sequence[str] | None = None,
    clusters_file: str | None = None,
    scope_file: str | None = None,
    clusters_matching: Sequence[str] | None = None,
    cohort: str = "",
    shard: str = "",
    cursor: str = "",
    page_clusters: int = 0,
    exclude: Sequence[str] | None = None,
    namespace: str | None = None,
    label_selector: str | None = None,
    field_selector: str | None = None,
    resource_version: str | None = None,
    fields: Sequence[str] | None = None,
    where: Sequence[str] | None = None,
    group_by: str | None = None,
    limit: int | None = None,
    sample: int | None = None,
    top: int | None = None,
    summary: bool = False,
    count: bool = False,
    only_nonzero: bool = False,
    include_receipts: bool = False,
    receipts_out: str | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_workers: int = DEFAULT_MAX_WORKERS,
    timeout_seconds: float = DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    total_timeout_seconds: float | None = None,
    auto_total_timeout: bool = False,
    max_retries: int = DEFAULT_MAX_RETRIES,
    circuit_breaker_threshold: int = CIRCUIT_BREAKER_THRESHOLD,
    cache_dir: str | None = None,
    cache_ttl: float = DEFAULT_CACHE_TTL_SECONDS,
    runner: CommandRunner = run_subprocess,
    environ: Mapping[str, str] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Execute a bounded, paginated, read-only Kubernetes query across multiple clusters."""
    _validate_resource_name(resource, group, version, namespace)
    if page_size < MIN_PAGE_SIZE or page_size > MAX_PAGE_SIZE:
        raise InvalidQueryError(f"--page-size must be between {MIN_PAGE_SIZE} and {MAX_PAGE_SIZE}")
    resolved_workers = resolve_max_workers(max_workers, environ=environ)
    if limit is not None and limit < 0:
        raise InvalidQueryError("--limit must be >= 0")
    if sample is not None and sample < 0:
        raise InvalidQueryError("--sample must be >= 0")
    if top is not None and top < 0:
        raise InvalidQueryError("--top must be >= 0")
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise InvalidQueryError("--timeout must be > 0")
    if total_timeout_seconds is not None and (not math.isfinite(total_timeout_seconds) or total_timeout_seconds < 0):
        raise InvalidQueryError("--total-timeout must be >= 0")
    if max_retries < 0:
        raise InvalidQueryError("--max-retries must be >= 0")
    if field_selector is not None and any(ord(ch) < ASCII_CONTROL_LIMIT for ch in field_selector):
        raise InvalidQueryError("--field-selector must not contain control characters")
    if resource_version is not None and any(ord(ch) < ASCII_CONTROL_LIMIT for ch in str(resource_version)):
        raise InvalidQueryError("--resource-version must not contain control characters")

    field_specs = parse_fields(fields)
    predicates = parse_predicates(where)
    group_by_cleaned = group_by.strip() if group_by and group_by.strip() else None
    group_by_tokens = parse_dot_path(group_by_cleaned) if group_by_cleaned else None
    cleaned_ns = namespace.strip() if namespace and namespace.strip() else None
    cleaned_resource = resource.strip()
    cleaned_rv = str(resource_version).strip() if resource_version is not None and str(resource_version).strip() else ""

    targets, excluded, discovery_receipts = resolve_targets(
        clusters=clusters,
        contexts=contexts,
        clusters_file=clusters_file,
        scope_file=scope_file,
        exclude=exclude,
        timeout_seconds=timeout_seconds,
        runner=runner,
    )
    if clusters_matching or (cohort and cohort.strip()):
        targets = filter_targets(targets, clusters_matching=clusters_matching or (), cohort=cohort)
    if shard and shard.strip():
        targets = shard_targets(targets, shard)

    page_next_cursor = ""
    if (cursor and cursor.strip()) or page_clusters:
        targets, page_next_cursor = paginate_targets(targets, cursor=cursor, page_clusters=page_clusters)

    effective_total_timeout = total_timeout_seconds
    if effective_total_timeout is None and auto_total_timeout and len(targets) > LARGE_FLEET_TIMEOUT_THRESHOLD:
        effective_total_timeout = DEFAULT_LARGE_FLEET_TIMEOUT_SECONDS
    deadline = (clock() + effective_total_timeout) if (effective_total_timeout and effective_total_timeout > 0) else None

    effective_summary = bool(summary or count)
    collect_rows = not effective_summary
    if not collect_rows:
        per_cluster_row_cap: int | None = 0
    elif sample is not None and limit is not None:
        per_cluster_row_cap = min(sample, limit)
    elif sample is not None:
        per_cluster_row_cap = sample
    else:
        per_cluster_row_cap = limit
    stop_early_on_limit = sample is None

    cache = FileTTLCache(cache_dir, default_ttl_seconds=cache_ttl)
    resource_discovery = _SharedResourceDiscovery(cache if cache.enabled else None)
    circuit = _CircuitBreaker(threshold=circuit_breaker_threshold)

    fields_key = [(f.alias, f.path) for f in field_specs]
    where_key = [(p.path, p.operator, p.raw_value) for p in predicates]

    def _base_cluster_payload(context: str) -> dict[str, Any]:
        return {
            "context": context,
            "resource": cleaned_resource,
            "group": group or "",
            "version": version or "",
            "namespace": cleaned_ns or "",
            "label_selector": label_selector or "",
            "field_selector": field_selector or "",
            "resource_version": cleaned_rv,
            "fields": fields_key,
            "where": where_key,
            "group_by": group_by_cleaned or "",
            "page_size": page_size,
        }

    outcomes: dict[str, _ClusterOutcome] = {}
    uncached_targets: list[ClusterTarget] = []
    cache_hits = 0

    for target in targets:
        if cache.enabled:
            base_payload = _base_cluster_payload(target.context)
            base_key = cache.make_key(CACHE_NAMESPACE_K8S_CLUSTER, base_payload)
            hit, raw_val = cache.get(base_key)
            restored = (
                _deserialize_cluster_outcome(
                    target, raw_val, collect_rows=collect_rows, effective_row_cap=per_cluster_row_cap
                )
                if hit
                else None
            )
            if restored is None and effective_summary:
                sum_key = cache.make_key(CACHE_NAMESPACE_K8S_CLUSTER, {**base_payload, "mode": "summary"})
                hit, raw_val = cache.get(sum_key)
                restored = (
                    _deserialize_cluster_outcome(target, raw_val, collect_rows=False, effective_row_cap=0)
                    if hit
                    else None
                )
            elif restored is None and per_cluster_row_cap is not None:
                cap_key = cache.make_key(
                    CACHE_NAMESPACE_K8S_CLUSTER,
                    {**base_payload, "row_cap": per_cluster_row_cap, "sample": sample is not None},
                )
                hit, raw_val = cache.get(cap_key)
                restored = (
                    _deserialize_cluster_outcome(
                        target, raw_val, collect_rows=True, effective_row_cap=per_cluster_row_cap
                    )
                    if hit
                    else None
                )
            if restored is not None:
                outcomes[target.context] = restored
                cache_hits += 1
                continue
        uncached_targets.append(target)

    effective_env = os.environ if environ is None else environ
    prefer_broker_policy = bool(
        effective_env.get(BROKER_URL_ENV, "").strip()
        or effective_env.get(BROKER_EXEC_URL_ENV, "").strip()
    )

    deadline_exceeded = False
    if uncached_targets:
        ordered_uncached = sorted(uncached_targets, key=lambda t: t.context)
        worker_count = min(resolved_workers, len(ordered_uncached))

        def _run_cluster(target: ClusterTarget) -> _ClusterOutcome:
            outcome = _query_one_cluster(
                target,
                resource=cleaned_resource,
                group=group,
                version=version,
                namespace=cleaned_ns,
                label_selector=label_selector,
                field_selector=field_selector,
                resource_version=cleaned_rv or None,
                fields=field_specs,
                predicates=predicates,
                group_by=group_by_cleaned,
                group_by_tokens=group_by_tokens,
                limit=limit,
                row_cap=per_cluster_row_cap,
                collect_rows=collect_rows,
                stop_early_on_limit=stop_early_on_limit,
                page_size=page_size,
                timeout_seconds=timeout_seconds,
                runner=runner,
                max_retries=max_retries,
                deadline=deadline,
                circuit=circuit,
                resource_discovery=resource_discovery,
                prefer_broker_policy=prefer_broker_policy,
                sleep_fn=sleep_fn,
                clock=clock,
            )
            if cache.enabled and outcome.succeeded and not outcome.deferred:
                base_payload = _base_cluster_payload(target.context)
                if collect_rows and not outcome.truncated and not outcome.row_limit_reached:
                    store_key = cache.make_key(CACHE_NAMESPACE_K8S_CLUSTER, base_payload)
                    cache.set(store_key, _serialize_cluster_outcome(outcome, include_rows=True))
                elif effective_summary:
                    store_key = cache.make_key(CACHE_NAMESPACE_K8S_CLUSTER, {**base_payload, "mode": "summary"})
                    cache.set(store_key, _serialize_cluster_outcome(outcome, include_rows=False))
                elif per_cluster_row_cap is not None:
                    store_key = cache.make_key(
                        CACHE_NAMESPACE_K8S_CLUSTER,
                        {**base_payload, "row_cap": per_cluster_row_cap, "sample": sample is not None},
                    )
                    cache.set(store_key, _serialize_cluster_outcome(outcome, include_rows=True))
            return outcome

        executor = ThreadPoolExecutor(max_workers=worker_count)
        timed_out_pool = False
        try:
            future_map = {executor.submit(_run_cluster, target): target for target in ordered_uncached}
            remaining = None if deadline is None else max(0.0, deadline - clock())
            try:
                for future in as_completed(future_map, timeout=remaining):
                    outcome = future.result()
                    outcomes[outcome.target.context] = outcome
                    if circuit.is_tripped() or (deadline is not None and clock() >= deadline):
                        if deadline is not None and clock() >= deadline:
                            deadline_exceeded = True
                        for pending in future_map:
                            pending.cancel()
                        break
            except FuturesTimeoutError:
                deadline_exceeded = True
                timed_out_pool = True
                for pending in future_map:
                    pending.cancel()
            for future, target in future_map.items():
                if target.context in outcomes:
                    continue
                if future.done() and not future.cancelled():
                    try:
                        outcomes[target.context] = future.result(timeout=0)
                        continue
                    except Exception:
                        pass
                reason = "deferred: circuit breaker open" if circuit.is_tripped() else "deferred: total timeout reached"
                outcomes[target.context] = _ClusterOutcome(target, False, 0, 0, False, [], {}, [], reason, deferred=True)
                timed_out_pool = True
        finally:
            executor.shutdown(wait=not timed_out_pool, cancel_futures=True)

    ordered_receipts = [r.to_dict() for r in discovery_receipts]
    live_receipts = ordered_receipts[:MAX_SAMPLE]
    all_rows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    deferred_contexts: list[str] = []
    by_cluster: dict[str, int] = {}
    by_group: dict[str, int] = {}
    succeeded = 0
    failed = 0
    scanned_total = 0
    matched_total = 0
    partial_scanned_total = 0
    partial_matched_total = 0
    api_truncated = False
    row_limit_reached = False

    for target in targets:
        outcome = outcomes[target.context]
        cluster_receipts = [r.to_dict() for r in outcome.receipts]
        ordered_receipts.extend(cluster_receipts)
        if not outcome.from_cache:
            live_receipts.extend(cluster_receipts[:MAX_SAMPLE - len(live_receipts)])
        api_truncated = api_truncated or outcome.truncated
        row_limit_reached = row_limit_reached or outcome.row_limit_reached
        if outcome.succeeded:
            succeeded += 1
            scanned_total += outcome.scanned
            matched_total += outcome.matched
            by_cluster[target.context] = outcome.matched
            if collect_rows and sample is None:
                all_rows.extend(outcome.rows)
            for label, grp_count in outcome.group_counts.items():
                by_group[label] = by_group.get(label, 0) + grp_count
        elif outcome.deferred:
            partial_scanned_total += outcome.scanned
            partial_matched_total += outcome.matched
            deferred_contexts.append(target.context)
            if "timeout" in outcome.error:
                deadline_exceeded = True
        else:
            partial_scanned_total += outcome.scanned
            partial_matched_total += outcome.matched
            failed += 1
            errors.append({"cluster": target.context, "error": outcome.error})

    if collect_rows:
        if sample is not None:
            final_cap = min(sample, limit) if limit is not None else sample
            all_rows = _sample_balanced_rows(targets, outcomes, final_cap)
            if matched_total > len(all_rows):
                row_limit_reached = True
        elif limit is not None and len(all_rows) > limit:
            all_rows = all_rows[:limit]
            row_limit_reached = True

    next_cursor = page_next_cursor
    next_cursor_inclusive = False
    resume_from_context = ""
    incoming_cursor = (cursor or "").strip()
    if deferred_contexts:
        deferred_set = set(deferred_contexts)
        sorted_all = sorted(targets, key=lambda t: t.context)
        prev_context = ""
        for target in sorted_all:
            if target.context in deferred_set:
                resume_from_context = target.context
                if prev_context:
                    next_cursor = prev_context
                else:
                    # First target in the slice was deferred: emit an explicit inclusive
                    # cursor so callers neither stop silently (empty cursor) nor echo the
                    # prior exclusive cursor unchanged.
                    next_cursor = f"{CURSOR_INCLUSIVE_PREFIX}{target.context}"
                    next_cursor_inclusive = True
                break
            prev_context = target.context

    if effective_summary or only_nonzero:
        by_cluster = {k: v for k, v in by_cluster.items() if v > 0}

    effective_top = DEFAULT_TOP if (effective_summary and top is None) else top
    by_cluster_total = len(by_cluster)
    by_cluster_truncated = False
    if effective_top is not None:
        sorted_clusters = sorted(by_cluster.items(), key=lambda kv: (-kv[1], kv[0]))
        if len(sorted_clusters) > effective_top:
            sorted_clusters = sorted_clusters[:effective_top]
            by_cluster_truncated = True
        by_cluster_out = dict(sorted_clusters)
    else:
        by_cluster_out = dict(sorted(by_cluster.items()))

    aggregates_out: dict[str, Any] = {"total": matched_total}
    if not count:
        aggregates_out["by_cluster"] = by_cluster_out
        if by_cluster_truncated:
            aggregates_out["by_cluster_total"] = by_cluster_total
            aggregates_out["by_cluster_truncated"] = True
    if group_by_cleaned is not None:
        sorted_groups = sorted(by_group.items(), key=lambda kv: (-kv[1], kv[0]))
        if effective_top is not None and len(sorted_groups) > effective_top:
            aggregates_out["by_group"] = dict(sorted_groups[:effective_top])
            aggregates_out["by_group_total"] = len(sorted_groups)
            aggregates_out["by_group_truncated"] = True
        else:
            aggregates_out["by_group"] = dict(sorted_groups)
    if cache_hits > 0:
        if len(targets) > 0 and cache_hits == len(targets):
            aggregates_out["cache_hit"] = True
        aggregates_out["cache_hits"] = cache_hits
        aggregates_out["cache_misses"] = len(targets) - cache_hits

    receipt_summary = compute_receipt_summary(ordered_receipts)
    if receipts_out:
        rec_path = Path(receipts_out)
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(
            json.dumps(ordered_receipts, separators=JSON_COMPACT_SEPARATORS, default=str) + "\n",
            encoding=UTF8_ENCODING,
        )

    omit_receipts = (effective_summary or len(ordered_receipts) > RAW_RECEIPTS_OMIT_THRESHOLD) and not include_receipts

    response: dict[str, Any] = {
        "schema": FLEET_QUERY_SCHEMA,
        "queried_at": utc_now_iso(),
        "resource": cleaned_resource,
        "clusters_total": len(targets),
        "clusters_succeeded": succeeded,
        "clusters_failed": failed,
        "clusters_deferred": len(deferred_contexts),
        "clusters_excluded": excluded,
        "truncated": api_truncated,
        "api_truncated": api_truncated,
        "row_limit_reached": row_limit_reached,
        "items_scanned": scanned_total,
        "items_matched": matched_total,
        "aggregates": aggregates_out,
        "receipt_summary": receipt_summary,
        "receipt_bundle": receipt_bundle(live_receipts, skipped=len(ordered_receipts) - len(live_receipts)),
        "next_cursor": next_cursor,
        "errors": errors,
    }
    if not effective_summary:
        response["rows"] = all_rows
    if omit_receipts:
        response["receipts_omitted"] = True
    else:
        response["receipts"] = ordered_receipts
    if receipts_out:
        response["receipts_file"] = str(receipts_out)
    if deferred_contexts:
        sorted_deferred = sorted(deferred_contexts)
        response["circuit_breaker_tripped"] = circuit.is_tripped()
        response["deadline_exceeded"] = deadline_exceeded
        response["resume_required"] = True
        response["resume_from_context"] = resume_from_context
        response["cursor_advanced"] = next_cursor != incoming_cursor
        if next_cursor_inclusive:
            response["next_cursor_inclusive"] = True
        cap = effective_top if effective_top is not None else DEFERRED_SAMPLE_CAP
        response["deferred_clusters"] = sorted_deferred[:cap]
        if len(sorted_deferred) > cap:
            response["deferred_clusters_truncated"] = True
    if partial_scanned_total > 0:
        response["partial_items_scanned"] = partial_scanned_total
    if partial_matched_total > 0:
        response["partial_items_matched"] = partial_matched_total
    return response
