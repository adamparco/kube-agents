"""Multi-cluster, strictly read-only, paginated Kubernetes scatter-gather queries."""

from __future__ import annotations

import re
import shlex
import json
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

from . import (
    DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    EXIT_OK,
    FLEET_QUERY_SCHEMA,
    UTF8_ENCODING,
    CommandReceipt,
    InvalidQueryError,
    PolicyRefusedError,
    sha256_hex,
    truncate_text,
    utc_now_iso,
)
from .cache import DEFAULT_CACHE_TTL_SECONDS, FileTTLCache
from .discovery import ClusterTarget, CommandRunner, KUBECTL_BIN, resolve_targets, run_subprocess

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
CACHE_NAMESPACE_K8S = "k8s"

DEFAULT_PAGE_SIZE = 200
MIN_PAGE_SIZE = 1
MAX_PAGE_SIZE = 5000
MAX_PAGES_PER_CLUSTER = 500
DEFAULT_MAX_WORKERS = 8
MIN_MAX_WORKERS = 1
MAX_MAX_WORKERS = 32
MIN_REQUEST_TIMEOUT_SECONDS = 1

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


@dataclass(frozen=True)
class Predicate:
    """One `--where` filter expression."""

    path: str
    tokens: tuple[Any, ...]
    operator: str
    raw_value: str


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
        "clusters_excluded": [],
        "truncated": False,
        "items_scanned": 0,
        "items_matched": 0,
        "rows": [],
        "aggregates": {"total": 0, "by_cluster": {}},
        "receipts": [],
        "errors": [{"cluster": ALL_CLUSTERS_MARKER, "rule": rule_id, "error": message}],
    }


def _validate_raw_path(raw_path: str) -> tuple[str, list[tuple[str, str]]]:
    if any(ch.isspace() or ord(ch) < ASCII_CONTROL_LIMIT for ch in raw_path):
        raise InvalidQueryError(f"Raw Kubernetes path contains whitespace or control characters: {raw_path!r}")
    parts = urlsplit(raw_path)
    if parts.scheme or parts.netloc:
        raise InvalidQueryError(f"Raw Kubernetes path must be relative (no scheme or host): {raw_path!r}")
    path_only = parts.path
    if not (path_only.startswith(RAW_API_CORE_PREFIX) or path_only.startswith(RAW_API_GROUP_PREFIX)):
        raise PolicyRefusedError(
            f"Raw Kubernetes path must start with {RAW_API_CORE_PREFIX} or {RAW_API_GROUP_PREFIX}",
            rule_id=RULE_PATH_REFUSED,
            payload=_refused_envelope(raw_path, "raw path outside /api/ or /apis/", RULE_PATH_REFUSED),
        )
    decoded_segments = [unquote(seg) for seg in path_only.split("/") if seg]
    for seg in decoded_segments:
        if seg == DOT_SEGMENT or "/" in seg:
            raise PolicyRefusedError(
                f"Raw Kubernetes path traversal segment refused: {raw_path!r}",
                rule_id=RULE_PATH_REFUSED,
                payload=_refused_envelope(raw_path, "raw path traversal refused", RULE_PATH_REFUSED),
            )
        if _is_blocked_resource_token(seg):
            msg = "Reading Kubernetes secrets via fleet_query is refused by policy."
            raise PolicyRefusedError(msg, rule_id=RULE_RESOURCE_REFUSED, payload=_refused_envelope(raw_path, msg, RULE_RESOURCE_REFUSED))
    extra_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k not in (LIMIT_QUERY_KEY, CONTINUE_QUERY_KEY)
    ]
    return path_only.rstrip("/"), extra_query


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
            predicates.append(Predicate(path=path, tokens=parse_dot_path(path), operator=op, raw_value=""))
            continue
        match = UNARY_SUFFIX_RE.fullmatch(clause)
        if match:
            path = match.group(1).strip()
            op = match.group(2)
            predicates.append(Predicate(path=path, tokens=parse_dot_path(path), operator=op, raw_value=""))
            continue
        match = CMP_OP_RE.fullmatch(clause)
        if match:
            path = match.group(1).strip()
            op = match.group(2)
            val = match.group(3).strip()
            predicates.append(Predicate(path=path, tokens=parse_dot_path(path), operator=op, raw_value=val))
            continue
        match = WORD_OP_RE.fullmatch(clause)
        if match:
            path = match.group(1).strip()
            op = match.group(2)
            val = match.group(3).strip()
            predicates.append(Predicate(path=path, tokens=parse_dot_path(path), operator=op, raw_value=val))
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
            return all(_compare_single(elem, predicate.operator, predicate.raw_value) for elem in values)
        return any(_compare_single(elem, predicate.operator, predicate.raw_value) for elem in values)
    if not found:
        return predicate.operator == OP_NE and _parse_scalar_literal(predicate.raw_value) is not None
    return _compare_single(value, predicate.operator, predicate.raw_value)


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
    receipt = CommandReceipt(
        command=shlex.join(argv),
        exit_code=exit_code,
        stdout_sha256=sha256_hex(stdout),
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
            return ResourceSpec(plural=plural, group=group, version=version, namespaced=namespaced), receipt, ""
    return None, receipt, f"Resource {resource!r} not found via kubectl api-resources"


def _build_collection_path(spec: ResourceSpec, namespace: str | None) -> str:
    if spec.group:
        prefix = f"{RAW_API_GROUP_PREFIX}{spec.group}/{spec.version}"
    else:
        prefix = f"{RAW_API_CORE_PREFIX}{spec.version}"
    if namespace and spec.namespaced:
        return f"{prefix}/{NAMESPACES_SEGMENT}/{quote(namespace, safe='')}/{spec.plural}"
    return f"{prefix}/{spec.plural}"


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


def _query_one_cluster(
    target: ClusterTarget,
    *,
    resource: str,
    group: str | None,
    version: str | None,
    namespace: str | None,
    label_selector: str | None,
    fields: Sequence[FieldSpec],
    predicates: Sequence[Predicate],
    group_by: str | None,
    group_by_tokens: tuple[Any, ...] | None,
    limit: int | None,
    page_size: int,
    timeout_seconds: float,
    runner: CommandRunner,
) -> _ClusterOutcome:
    receipts: list[CommandReceipt] = []
    extra_params: list[tuple[str, str]] = []

    if resource.startswith("/"):
        base_path, extra_params = _validate_raw_path(resource)
    else:
        lowered = resource.strip().lower()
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
        elif DOT_SEPARATOR in lowered and lowered.split(DOT_SEPARATOR, 1)[0] in KNOWN_RESOURCES and KNOWN_RESOURCES[lowered.split(DOT_SEPARATOR, 1)[0]].group == lowered.split(DOT_SEPARATOR, 1)[1]:
            spec = KNOWN_RESOURCES[lowered.split(DOT_SEPARATOR, 1)[0]]
        else:
            discovered, disc_receipt, disc_err = _discover_resource_via_kubectl(target, lowered, timeout_seconds, runner)
            receipts.append(disc_receipt)
            if discovered is None:
                return _ClusterOutcome(target, False, 0, 0, False, [], {}, receipts, disc_err)
            spec = discovered
        if _is_blocked_resource_token(spec.plural):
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
        base_path = _build_collection_path(spec, namespace)

    if label_selector:
        extra_params = [pair for pair in extra_params if pair[0] != LABEL_SELECTOR_QUERY_KEY]
        extra_params.append((LABEL_SELECTOR_QUERY_KEY, label_selector))

    request_timeout = max(MIN_REQUEST_TIMEOUT_SECONDS, int(timeout_seconds))
    cont_token = ""
    scanned = 0
    matched = 0
    truncated = False
    rows: list[dict[str, Any]] = []
    group_counts: dict[str, int] = {}

    for page_index in range(MAX_PAGES_PER_CLUSTER):
        page_params = list(extra_params)
        if cont_token:
            page_params.append((CONTINUE_QUERY_KEY, cont_token))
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
        exit_code, stdout, stderr, duration_ms = runner(argv, timeout_seconds)
        receipts.append(
            CommandReceipt(
                command=shlex.join(argv),
                exit_code=exit_code,
                stdout_sha256=sha256_hex(stdout),
                duration_ms=duration_ms,
            )
        )
        if exit_code != EXIT_OK:
            err_msg = truncate_text(stderr.decode(UTF8_ENCODING, errors="replace")) or f"kubectl exited {exit_code}"
            return _ClusterOutcome(target, False, scanned, matched, truncated, rows, group_counts, receipts, err_msg)

        try:
            payload = json.loads(stdout.decode(UTF8_ENCODING))
        except ValueError as exc:
            return _ClusterOutcome(
                target,
                False,
                scanned,
                matched,
                truncated,
                rows,
                group_counts,
                receipts,
                f"Invalid JSON response from cluster: {exc}",
            )
        if not isinstance(payload, dict):
            return _ClusterOutcome(
                target, False, scanned, matched, truncated, rows, group_counts, receipts, "Unexpected non-object JSON"
            )

        payload_kind = str(payload.get("kind", ""))
        if payload_kind.lower() in BLOCKED_KIND_NAMES:
            return _ClusterOutcome(
                target,
                False,
                scanned,
                matched,
                truncated,
                rows,
                group_counts,
                receipts,
                "Reading Kubernetes secrets via fleet_query is refused by policy.",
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
            if limit is None or len(rows) < limit:
                rows.append(row)
            else:
                truncated = True

        if not cont_token:
            break
        if limit is not None and group_by is None and len(rows) >= limit:
            truncated = True
            break
        if page_index == MAX_PAGES_PER_CLUSTER - 1:
            truncated = True

    return _ClusterOutcome(target, True, scanned, matched, truncated, rows, group_counts, receipts)


def query_k8s(
    *,
    resource: str,
    group: str | None = None,
    version: str | None = None,
    clusters: Sequence[str] | None = None,
    contexts: Sequence[str] | None = None,
    exclude: Sequence[str] | None = None,
    namespace: str | None = None,
    label_selector: str | None = None,
    fields: Sequence[str] | None = None,
    where: Sequence[str] | None = None,
    group_by: str | None = None,
    limit: int | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_workers: int = DEFAULT_MAX_WORKERS,
    timeout_seconds: float = DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    cache_dir: str | None = None,
    cache_ttl: float = DEFAULT_CACHE_TTL_SECONDS,
    runner: CommandRunner = run_subprocess,
) -> dict[str, Any]:
    """Execute a bounded, paginated, read-only Kubernetes query across multiple clusters."""
    _validate_resource_name(resource, group, version, namespace)
    if page_size < MIN_PAGE_SIZE or page_size > MAX_PAGE_SIZE:
        raise InvalidQueryError(f"--page-size must be between {MIN_PAGE_SIZE} and {MAX_PAGE_SIZE}")
    if max_workers < MIN_MAX_WORKERS or max_workers > MAX_MAX_WORKERS:
        raise InvalidQueryError(f"--max-workers must be between {MIN_MAX_WORKERS} and {MAX_MAX_WORKERS}")
    if limit is not None and limit < 0:
        raise InvalidQueryError("--limit must be >= 0")
    if timeout_seconds <= 0:
        raise InvalidQueryError("--timeout must be > 0")

    field_specs = parse_fields(fields)
    predicates = parse_predicates(where)
    group_by_cleaned = group_by.strip() if group_by and group_by.strip() else None
    group_by_tokens = parse_dot_path(group_by_cleaned) if group_by_cleaned else None
    cleaned_ns = namespace.strip() if namespace and namespace.strip() else None
    cleaned_resource = resource.strip()

    targets, excluded, discovery_receipts = resolve_targets(
        clusters=clusters,
        contexts=contexts,
        exclude=exclude,
        timeout_seconds=timeout_seconds,
        runner=runner,
    )

    cache = FileTTLCache(cache_dir, default_ttl_seconds=cache_ttl)
    cache_key = ""
    if cache.enabled:
        cache_key = cache.make_key(
            CACHE_NAMESPACE_K8S,
            {
                "resource": cleaned_resource,
                "group": group or "",
                "version": version or "",
                "contexts": [t.context for t in targets],
                "excluded": excluded,
                "namespace": cleaned_ns or "",
                "label_selector": label_selector or "",
                "fields": [(f.alias, f.path) for f in field_specs],
                "where": [(p.path, p.operator, p.raw_value) for p in predicates],
                "group_by": group_by_cleaned or "",
                "limit": limit,
                "page_size": page_size,
            },
        )
        hit, cached_value = cache.get(cache_key)
        if hit and isinstance(cached_value, dict):
            result = dict(cached_value)
            aggregates = dict(result.get("aggregates") or {})
            aggregates["cache_hit"] = True
            result["aggregates"] = aggregates
            return result

    outcomes: dict[str, _ClusterOutcome] = {}
    if targets:
        worker_count = min(max_workers, len(targets))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            future_map = {
                executor.submit(
                    _query_one_cluster,
                    target,
                    resource=cleaned_resource,
                    group=group,
                    version=version,
                    namespace=cleaned_ns,
                    label_selector=label_selector,
                    fields=field_specs,
                    predicates=predicates,
                    group_by=group_by_cleaned,
                    group_by_tokens=group_by_tokens,
                    limit=limit,
                    page_size=page_size,
                    timeout_seconds=timeout_seconds,
                    runner=runner,
                ): target
                for target in targets
            }
            for future in as_completed(future_map):
                outcome = future.result()
                outcomes[outcome.target.context] = outcome

    ordered_receipts = [r.to_dict() for r in discovery_receipts]
    all_rows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    by_cluster: dict[str, int] = {}
    by_group: dict[str, int] = {}
    succeeded = 0
    failed = 0
    scanned_total = 0
    matched_total = 0
    truncated = False

    for target in targets:
        outcome = outcomes[target.context]
        ordered_receipts.extend(r.to_dict() for r in outcome.receipts)
        scanned_total += outcome.scanned
        matched_total += outcome.matched
        truncated = truncated or outcome.truncated
        if outcome.succeeded:
            succeeded += 1
            by_cluster[target.context] = outcome.matched
            all_rows.extend(outcome.rows)
            for label, count in outcome.group_counts.items():
                by_group[label] = by_group.get(label, 0) + count
        else:
            failed += 1
            errors.append({"cluster": target.context, "error": outcome.error})

    if limit is not None and len(all_rows) > limit:
        all_rows = all_rows[:limit]
        truncated = True

    aggregates_out: dict[str, Any] = {
        "total": matched_total,
        "by_cluster": dict(sorted(by_cluster.items())),
    }
    if group_by_cleaned is not None:
        aggregates_out["by_group"] = dict(sorted(by_group.items(), key=lambda kv: (-kv[1], kv[0])))

    response: dict[str, Any] = {
        "schema": FLEET_QUERY_SCHEMA,
        "queried_at": utc_now_iso(),
        "resource": cleaned_resource,
        "clusters_total": len(targets),
        "clusters_succeeded": succeeded,
        "clusters_failed": failed,
        "clusters_excluded": excluded,
        "truncated": truncated,
        "items_scanned": scanned_total,
        "items_matched": matched_total,
        "rows": all_rows,
        "aggregates": aggregates_out,
        "receipts": ordered_receipts,
        "errors": errors,
    }
    if cache.enabled and failed == 0 and cache_key:
        cache.set(cache_key, response)
    return response
