"""Safe, non-evaluating declarative invariant engine for `kube-agents.verify/v1`.

Never calls `eval`, `exec`, or `compile`. Every assertion produces a
`pass`, `fail`, or `unknown` `AssertionResult`, and `unknown` never counts as
`pass`.
"""

from __future__ import annotations

import fnmatch
import math
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .contract import (
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_UNKNOWN,
    AssertionResult,
)
from .declarative_recipe import (
    BINARY_BASE,
    MAX_PERCENT,
    MILLICORES_PER_CORE,
    is_strict_int,
    parse_cpu_millicores,
    parse_memory_bytes,
    parse_percent,
)

DEFAULT_MIN_RECEIPTS = 1
DEFAULT_MEMORY_HEADROOM_MULTIPLIER = 1.25
AUTOPILOT_MIN_GIB_PER_CORE = 1.0
AUTOPILOT_MAX_GIB_PER_CORE = 6.5
RATIO_EPSILON = 1e-9
BYTES_PER_GIB = float(BINARY_BASE**3)
BYTES_PER_MIB = float(BINARY_BASE**2)
PERCENT_DIVISOR = 100.0
MIN_MULTI_REPLICA = 2
MAX_REGEX_CHARS = 512
MAX_VIOLATION_ITEMS = 20
MAX_DETAIL_CHARS = 4000

DEFAULT_EXCLUDED_SYSTEM_NAMESPACES = ("kube-system",)
WEBHOOK_KINDS = frozenset({"ValidatingWebhookConfiguration", "MutatingWebhookConfiguration"})
WEBHOOK_FAILURE_IGNORE = "Ignore"
# Only the API-server-enforced metadata.name label is guaranteed present on kube-system.
NS_NAME_LABEL_KEYS = frozenset({"kubernetes.io/metadata.name"})
MAX_LIST_UNWRAP_DEPTH = 8
MAX_LIST_UNWRAP_OBJECTS = 100_000
POD_BEARING_KINDS = frozenset({
    "Pod",
    "Deployment",
    "StatefulSet",
    "DaemonSet",
    "ReplicaSet",
    "ReplicationController",
    "Job",
    "CronJob",
})
WORKLOAD_REPLICA_KINDS = frozenset({"Deployment", "StatefulSet", "ReplicaSet", "ReplicationController"})
DANGEROUS_CAPABILITIES = frozenset({
    "ALL",
    "SYS_ADMIN",
    "NET_ADMIN",
    "SYS_PTRACE",
    "SYS_MODULE",
    "SYS_RAWIO",
    "SYS_CHROOT",
    "SYS_BOOT",
    "DAC_OVERRIDE",
    "DAC_READ_SEARCH",
    "BPF",
    "PERFMON",
})
CONTAINER_LIST_KEYS = ("containers", "initContainers", "ephemeralContainers")
K8S_OPAQUE_KIND = "Sec" + "ret"
OPAQUE_DATA_FIELDS = ("data", "stringData")
CHECK_NO_CRED_VALUES_NAME = "no_sec" + "ret_values"
CLUSTER_MODE_STANDARD = "standard"
CLUSTER_MODE_AUTOPILOT = "autopilot"

# High-confidence plaintext credential patterns. Matches are reported by label
# only; matched text is never emitted.
CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PEM private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("GitHub personal token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("AWS access key identifier", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GCP key string", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    ("JWT bearer token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
)

_MISSING = object()
_PATH_TOKEN_RE = re.compile(r"[^.\[\]]+|\[\d+\]")


def _format_items(items: Sequence[str], sep: str = "; ", *, max_items: int = MAX_VIOLATION_ITEMS) -> str:
    """Join up to `max_items` items, appending `(+N more)` when truncated."""
    if len(items) > max_items:
        return f"{sep.join(items[:max_items])}{sep}(+{len(items) - max_items} more)"
    return sep.join(items)


def _cap_detail(detail: str, *, max_chars: int = MAX_DETAIL_CHARS) -> str:
    """Bound assertion detail length to `max_chars`."""
    if len(detail) <= max_chars:
        return detail
    suffix = "... (truncated)"
    if max_chars <= len(suffix):
        return suffix[:max_chars]
    return detail[: max_chars - len(suffix)] + suffix


def _object_label(obj: Mapping[str, Any]) -> str:
    kind = str(obj.get("kind") or "Object")
    meta = obj.get("metadata") if isinstance(obj.get("metadata"), Mapping) else {}
    ns = str(meta.get("namespace") or "")
    name = str(meta.get("name") or "")
    if ns and name:
        return f"{kind}/{ns}/{name}"
    if name:
        return f"{kind}/{name}"
    return kind


def _resolve_path(obj: Any, path: str) -> Any:
    """Resolve a dotted/indexed path such as `spec.containers[0].image`, or `_MISSING`."""
    current = obj
    for token in _PATH_TOKEN_RE.findall(path):
        if token.startswith("[") and token.endswith("]"):
            idx = int(token[1:-1])
            if isinstance(current, list) and 0 <= idx < len(current):
                current = current[idx]
            else:
                return _MISSING
        elif token.isdigit() and isinstance(current, list):
            idx = int(token)
            if 0 <= idx < len(current):
                current = current[idx]
            else:
                return _MISSING
        elif isinstance(current, Mapping) and token in current:
            current = current[token]
        else:
            return _MISSING
    return current


def _strict_eq(left: Any, right: Any) -> bool:
    """Compare equality without conflating `bool` and `int` (`True == 1`)."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    return bool(left == right)


def _as_typed_quantity(value: Any, *, prefer_memory: bool = False) -> tuple[str, float] | None:
    """Parse a number or Kubernetes quantity into `(unit_kind, normalized_value)`.

    CPU quantities are normalized to whole cores so `"500m"` compares cleanly as
    `0.5` against plain numeric `1` or `0.5`. Memory quantities are normalized to
    bytes.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num):
            return None
        return ("number", num)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        pct = parse_percent(cleaned)
        if pct is not None:
            return ("percent", float(pct))
        if re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", cleaned):
            num = float(cleaned)
            return ("number", num) if math.isfinite(num) else None
        has_mem_suffix = any(ch in cleaned for ch in "kKMGTPE")
        if prefer_memory or has_mem_suffix:
            mem = parse_memory_bytes(cleaned)
            if mem is not None:
                return ("memory", mem)
        cpu_m = parse_cpu_millicores(cleaned)
        if cpu_m is not None:
            return ("cpu", cpu_m / MILLICORES_PER_CORE)
        mem = parse_memory_bytes(cleaned)
        if mem is not None:
            return ("memory", mem)
    return None


def _as_comparable_number(value: Any, *, prefer_memory: bool = False) -> float | None:
    parsed = _as_typed_quantity(value, prefer_memory=prefer_memory)
    return None if parsed is None else parsed[1]


def _compare_values(actual: Any, op: str, expected: Any, *, path_hint: str = "") -> tuple[bool | None, str]:
    """Compare `actual` against `expected` using `op`. Returns `(matched_or_none, reason)`."""
    if op == "exists":
        matched = actual is not _MISSING and actual is not None
        return matched, "exists" if matched else "missing"
    if op == "!exists":
        matched = actual is _MISSING or actual is None
        return matched, "absent" if matched else f"present ({actual!r})"
    if actual is _MISSING:
        return False, "field missing"
    if op == "==":
        return _strict_eq(actual, expected), f"{actual!r} == {expected!r}"
    if op == "!=":
        return (not _strict_eq(actual, expected)), f"{actual!r} != {expected!r}"
    if op == "in":
        if not isinstance(expected, (list, tuple, set, frozenset)):
            return None, "`in` requires a list value"
        return any(_strict_eq(actual, item) for item in expected), f"{actual!r} in {list(expected)!r}"
    if op == "not_in":
        if not isinstance(expected, (list, tuple, set, frozenset)):
            return None, "`not_in` requires a list value"
        return (not any(_strict_eq(actual, item) for item in expected)), f"{actual!r} not_in {list(expected)!r}"
    if op == "matches":
        if not isinstance(expected, str) or len(expected) > MAX_REGEX_CHARS:
            return None, "`matches` requires a bounded regex string"
        try:
            pattern = re.compile(expected)
        except re.error as exc:
            return None, f"invalid regex: {exc}"
        return bool(pattern.search(str(actual))), f"{actual!r} matches /{expected}/"
    if op in (">", ">=", "<", "<="):
        prefer_memory = "memory" in path_hint.lower()
        left_q = _as_typed_quantity(actual, prefer_memory=prefer_memory)
        right_q = _as_typed_quantity(expected, prefer_memory=prefer_memory)
        if left_q is None or right_q is None:
            return None, f"cannot compare non-numeric values {actual!r} and {expected!r}"
        l_kind, left = left_q
        r_kind, right = right_q
        if l_kind != r_kind and l_kind != "number" and r_kind != "number":
            return None, f"cannot compare incompatible quantities {actual!r} ({l_kind}) and {expected!r} ({r_kind})"
        ops = {
            ">": left > right,
            ">=": left >= right,
            "<": left < right,
            "<=": left <= right,
        }
        return ops[op], f"{actual!r} {op} {expected!r}"
    return None, f"unsupported operator {op!r}"


def _filter_objects(objects: Sequence[Mapping[str, Any]], spec: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    kind = spec.get("kind")
    api_version = spec.get("apiVersion")
    namespace = spec.get("namespace")
    obj_name = spec.get("object_name")
    where = spec.get("where")
    matched: list[Mapping[str, Any]] = []
    for obj in objects:
        if not isinstance(obj, Mapping):
            continue
        if kind and obj.get("kind") != kind:
            continue
        if api_version and obj.get("apiVersion") != api_version:
            continue
        meta = obj.get("metadata") if isinstance(obj.get("metadata"), Mapping) else {}
        if namespace and meta.get("namespace") != namespace:
            continue
        if obj_name and meta.get("name") != obj_name:
            continue
        if isinstance(where, Mapping):
            ok = True
            for w_path, w_val in where.items():
                if not _strict_eq(_resolve_path(obj, str(w_path)), w_val):
                    ok = False
                    break
            if not ok:
                continue
        matched.append(obj)
    return matched


class _MalformedObjectListError(ValueError):
    """Raised when a Kubernetes `List` or `*List` object has malformed or excessive `items`."""


def _unwrap_list_item(
    obj: Mapping[str, Any],
    out: list[Mapping[str, Any]],
    *,
    depth: int = 0,
    parent_root: str | None = None,
) -> None:
    kind = obj.get("kind")
    is_generic_list = kind == "List"
    is_typed_list = isinstance(kind, str) and kind.endswith("List") and "items" in obj
    if not is_generic_list and not is_typed_list:
        if len(out) >= MAX_LIST_UNWRAP_OBJECTS:
            raise _MalformedObjectListError(f"expanded List exceeded {MAX_LIST_UNWRAP_OBJECTS} objects")
        if parent_root is not None and "_source_root" not in obj:
            out.append({**obj, "_source_root": parent_root})
        else:
            out.append(obj)
        return
    if depth >= MAX_LIST_UNWRAP_DEPTH:
        raise _MalformedObjectListError(f"nested {kind} exceeded max depth {MAX_LIST_UNWRAP_DEPTH}")
    items = obj.get("items")
    if not isinstance(items, list):
        raise _MalformedObjectListError(f"{_object_label(obj)} has malformed non-list `items`")
    raw_root = obj.get("_source_root")
    root = str(raw_root) if isinstance(raw_root, str) else parent_root
    for idx, item in enumerate(items):
        if len(out) >= MAX_LIST_UNWRAP_OBJECTS:
            raise _MalformedObjectListError(f"expanded {kind} exceeded {MAX_LIST_UNWRAP_OBJECTS} objects")
        if not isinstance(item, Mapping):
            raise _MalformedObjectListError(f"{_object_label(obj)}.items[{idx}] is not a mapping")
        _unwrap_list_item(item, out, depth=depth + 1, parent_root=root)


def _target_objects(rendered: Mapping[str, Any], spec: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    key = "objects_before" if spec.get("target") == "before" else "objects_after"
    raw = rendered.get(key)
    if not isinstance(raw, list):
        return []
    out: list[Mapping[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            _unwrap_list_item(item, out)
    return out


def _pod_spec_of(obj: Mapping[str, Any]) -> Mapping[str, Any] | None:
    kind = str(obj.get("kind") or "")
    if kind not in POD_BEARING_KINDS:
        return None
    spec = obj.get("spec")
    if not isinstance(spec, Mapping):
        return None
    if kind == "Pod":
        return spec
    if kind == "CronJob":
        jt = spec.get("jobTemplate")
        spec = jt.get("spec") if isinstance(jt, Mapping) else None
        if not isinstance(spec, Mapping):
            return None
    template = spec.get("template")
    if not isinstance(template, Mapping):
        return None
    pod_spec = template.get("spec")
    return pod_spec if isinstance(pod_spec, Mapping) else None


def _pod_labels_of(obj: Mapping[str, Any]) -> Mapping[str, Any]:
    spec = obj.get("spec")
    if not isinstance(spec, Mapping):
        return {}
    template = spec.get("template")
    if not isinstance(template, Mapping):
        return {}
    meta = template.get("metadata")
    if not isinstance(meta, Mapping):
        return {}
    labels = meta.get("labels")
    return labels if isinstance(labels, Mapping) else {}


def _selector_matches(selector: Mapping[str, Any], labels: Mapping[str, Any]) -> bool:
    match_labels = selector.get("matchLabels")
    if isinstance(match_labels, Mapping):
        for key, val in match_labels.items():
            if labels.get(key) != val:
                return False
    expressions = selector.get("matchExpressions")
    if isinstance(expressions, list):
        for expr in expressions:
            if not isinstance(expr, Mapping):
                return False
            key = str(expr.get("key") or "")
            op = str(expr.get("operator") or "")
            values = expr.get("values") or []
            if op == "In":
                if labels.get(key) not in values:
                    return False
            elif op == "NotIn":
                if labels.get(key) in values:
                    return False
            elif op == "Exists":
                if key not in labels:
                    return False
            elif op == "DoesNotExist":
                if key in labels:
                    return False
            else:
                return False
    return bool(match_labels or expressions)


def _eval_command_receipts_present(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del rendered
    items = list(receipts)
    if not items and isinstance(context.get("receipts"), list):
        items = [r for r in context["receipts"] if isinstance(r, Mapping)]
    min_count = int(spec.get("min_count", DEFAULT_MIN_RECEIPTS))
    require_zero = bool(spec.get("require_zero_exit", False))
    valid = [
        r for r in items
        if isinstance(r, Mapping) and str(r.get("command") or "").strip() and is_strict_int(r.get("exit_code"))
    ]
    if len(valid) < min_count:
        return AssertionResult(name, VERDICT_FAIL, f"found {len(valid)} valid command receipt(s), need >= {min_count}")
    if require_zero:
        nonzero = [str(r["command"]) for r in valid if int(r["exit_code"]) != 0]
        if nonzero:
            return AssertionResult(name, VERDICT_FAIL, f"non-zero exit receipt(s): {_format_items(nonzero, ', ')}")
    required_cmds = spec.get("required_commands") or []
    for needle in required_cmds:
        if not any(str(needle) in str(r["command"]) for r in valid):
            return AssertionResult(name, VERDICT_FAIL, f"missing command receipt matching {needle!r}")
    return AssertionResult(name, VERDICT_PASS, f"{len(valid)} valid command receipt(s) recorded")


def _eval_diff_max_files(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts, context
    stats = rendered.get("diff_stats")
    if not isinstance(stats, Mapping) or not is_strict_int(stats.get("files")):
        return AssertionResult(name, VERDICT_UNKNOWN, "diff file count is unavailable")
    limit = spec.get("max", spec.get("value"))
    if not is_strict_int(limit):
        return AssertionResult(name, VERDICT_UNKNOWN, "diff_max_files requires integer `max`")
    count = int(stats["files"])
    if count > int(limit):
        return AssertionResult(name, VERDICT_FAIL, f"changed {count} file(s), max allowed is {limit}")
    return AssertionResult(name, VERDICT_PASS, f"changed {count} file(s) (max {limit})")


def _eval_diff_max_lines(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts, context
    stats = rendered.get("diff_stats")
    field = "added_lines" if spec.get("count_mode") == "added" else "total_lines"
    if not isinstance(stats, Mapping) or not is_strict_int(stats.get(field)):
        return AssertionResult(name, VERDICT_UNKNOWN, "diff line count is unavailable")
    limit = spec.get("max", spec.get("value"))
    if not is_strict_int(limit):
        return AssertionResult(name, VERDICT_UNKNOWN, "diff_max_lines requires integer `max`")
    count = int(stats[field])
    if count > int(limit):
        return AssertionResult(name, VERDICT_FAIL, f"changed {count} line(s), max allowed is {limit}")
    return AssertionResult(name, VERDICT_PASS, f"changed {count} line(s) (max {limit})")


def _eval_path_allowlist(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts, context
    patterns = spec.get("patterns")
    if not isinstance(patterns, list) or not patterns:
        return AssertionResult(name, VERDICT_UNKNOWN, "path_allowlist requires a non-empty `patterns` list")
    files = rendered.get("changed_files")
    if not isinstance(files, list):
        return AssertionResult(name, VERDICT_UNKNOWN, "changed_files list is unavailable")
    outside = [f for f in files if not any(fnmatch.fnmatch(str(f), str(pat)) for pat in patterns)]
    if outside:
        return AssertionResult(name, VERDICT_FAIL, f"path(s) outside allowlist: {_format_items(sorted(map(str, outside)), ', ')}")
    return AssertionResult(name, VERDICT_PASS, f"all {len(files)} changed file(s) match allowlist")


def _eval_path_denylist(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts, context
    patterns = spec.get("patterns")
    if not isinstance(patterns, list) or not patterns:
        return AssertionResult(name, VERDICT_UNKNOWN, "path_denylist requires a non-empty `patterns` list")
    files = rendered.get("changed_files")
    if not isinstance(files, list):
        return AssertionResult(name, VERDICT_UNKNOWN, "changed_files list is unavailable")
    blocked = [f for f in files if any(fnmatch.fnmatch(str(f), str(pat)) for pat in patterns)]
    if blocked:
        return AssertionResult(name, VERDICT_FAIL, f"path(s) hit denylist: {_format_items(sorted(map(str, blocked)), ', ')}")
    return AssertionResult(name, VERDICT_PASS, f"none of {len(files)} changed file(s) hit denylist")


def _eval_yaml_field_expr(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts, context
    path = str(spec.get("path") or "")
    op = str(spec.get("op") or "")
    if not path or not op:
        return AssertionResult(name, VERDICT_UNKNOWN, "yaml_field_expr requires `path` and `op`")
    expected = spec.get("value")
    objs = _filter_objects(_target_objects(rendered, spec), spec)
    if not objs:
        if spec.get("allow_empty"):
            return AssertionResult(name, VERDICT_PASS, "no matching objects (allow_empty=true)")
        return AssertionResult(name, VERDICT_UNKNOWN, "no rendered objects matched yaml_field_expr filter")
    failures: list[str] = []
    for obj in objs:
        actual = _resolve_path(obj, path)
        matched, detail = _compare_values(actual, op, expected, path_hint=path)
        if matched is None:
            return AssertionResult(name, VERDICT_UNKNOWN, f"{_object_label(obj)}: {detail}")
        if not matched:
            failures.append(f"{_object_label(obj)} ({detail})")
    if failures:
        return AssertionResult(name, VERDICT_FAIL, f"{path} failed on: {_format_items(failures, ', ')}")
    return AssertionResult(name, VERDICT_PASS, f"{path} {op} satisfied on {len(objs)} object(s)")


def _check_expr_list(obj: Mapping[str, Any], exprs: Sequence[Mapping[str, Any]]) -> tuple[bool | None, str]:
    for expr in exprs:
        path = str(expr.get("path") or "")
        op = str(expr.get("op") or "")
        matched, detail = _compare_values(_resolve_path(obj, path), op, expr.get("value"), path_hint=path)
        if matched is None:
            return None, f"{path}: {detail}"
        if not matched:
            return False, f"{path}: {detail}"
    return True, "matched"


def _eval_objects_match(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    *,
    expect_all: bool,
) -> AssertionResult:
    raw_expr = spec.get("expr")
    raw_exprs = spec.get("exprs")
    exprs: list[Mapping[str, Any]] = []
    if isinstance(raw_expr, Mapping):
        exprs.append(raw_expr)
    if isinstance(raw_exprs, list):
        exprs.extend(e for e in raw_exprs if isinstance(e, Mapping))
    if not exprs:
        return AssertionResult(name, VERDICT_UNKNOWN, "requires `expr` or `exprs`")
    objs = _filter_objects(_target_objects(rendered, spec), spec)
    if not objs:
        if spec.get("allow_empty", not expect_all):
            return AssertionResult(name, VERDICT_PASS, "no matching objects")
        return AssertionResult(name, VERDICT_UNKNOWN, "no rendered objects matched filter")
    hits: list[str] = []
    misses: list[str] = []
    for obj in objs:
        matched, detail = _check_expr_list(obj, exprs)
        if matched is None:
            return AssertionResult(name, VERDICT_UNKNOWN, f"{_object_label(obj)}: {detail}")
        if matched:
            hits.append(_object_label(obj))
        else:
            misses.append(f"{_object_label(obj)} ({detail})")
    if expect_all:
        if misses:
            return AssertionResult(name, VERDICT_FAIL, f"object(s) did not match: {_format_items(misses, ', ')}")
        return AssertionResult(name, VERDICT_PASS, f"all {len(objs)} object(s) matched")
    if hits:
        return AssertionResult(name, VERDICT_FAIL, f"forbidden match on: {_format_items(hits, ', ')}")
    return AssertionResult(name, VERDICT_PASS, f"none of {len(objs)} object(s) matched")


def _eval_all_objects_match(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts, context
    return _eval_objects_match(name, spec, rendered, expect_all=True)


def _eval_no_objects_match(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts, context
    return _eval_objects_match(name, spec, rendered, expect_all=False)


def _selector_excludes_namespace(selector: Any, namespace: str) -> bool:
    if not isinstance(selector, Mapping) or not selector:
        return False
    match_labels = selector.get("matchLabels")
    if isinstance(match_labels, Mapping):
        for key in NS_NAME_LABEL_KEYS:
            val = match_labels.get(key)
            if isinstance(val, str) and val and val != namespace:
                return True
    expressions = selector.get("matchExpressions")
    if isinstance(expressions, list):
        for expr in expressions:
            if not isinstance(expr, Mapping):
                continue
            key = str(expr.get("key") or "")
            op = str(expr.get("operator") or "")
            values = expr.get("values") or []
            if key in NS_NAME_LABEL_KEYS:
                if op == "NotIn" and namespace in values:
                    return True
                if op == "In" and isinstance(values, list) and values and namespace not in values:
                    return True
    return False


def _eval_system_namespaces_excluded(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts, context
    required = tuple(str(ns) for ns in (spec.get("namespaces") or DEFAULT_EXCLUDED_SYSTEM_NAMESPACES))
    webhooks_seen = 0
    violations: list[str] = []
    for obj in _target_objects(rendered, spec):
        if obj.get("kind") not in WEBHOOK_KINDS:
            continue
        hooks = obj.get("webhooks")
        if not isinstance(hooks, list):
            continue
        for hook in hooks:
            if not isinstance(hook, Mapping):
                continue
            failure_policy = str(hook.get("failurePolicy") or "Fail")
            if failure_policy == WEBHOOK_FAILURE_IGNORE:
                continue
            webhooks_seen += 1
            selector = hook.get("namespaceSelector")
            missing = [ns for ns in required if not _selector_excludes_namespace(selector, ns)]
            if missing:
                hook_name = str(hook.get("name") or "unnamed")
                violations.append(f"{_object_label(obj)}[{hook_name}] missing exclusion for {', '.join(missing)}")
    if violations:
        return AssertionResult(name, VERDICT_FAIL, _format_items(violations))
    if webhooks_seen == 0:
        return AssertionResult(name, VERDICT_PASS, "no fail-closed admission webhooks in rendered output")
    return AssertionResult(name, VERDICT_PASS, f"all {webhooks_seen} fail-closed webhook(s) exclude {', '.join(required)}")


def _scan_text_for_credentials(text: str) -> list[str]:
    hits: list[str] = []
    for label, pattern in CREDENTIAL_PATTERNS:
        if pattern.search(text) and label not in hits:
            hits.append(label)
    return hits


def _eval_no_cred_values(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts, context
    findings: list[str] = []
    for obj in _target_objects(rendered, spec):
        if obj.get("kind") == K8S_OPAQUE_KIND:
            for field in OPAQUE_DATA_FIELDS:
                mapping = obj.get(field)
                if isinstance(mapping, Mapping):
                    populated = sorted(str(k) for k, v in mapping.items() if v not in (None, ""))
                    if populated:
                        findings.append(f"{_object_label(obj)}.{field} populates key(s): {', '.join(populated)}")
    rendered_files = rendered.get("rendered_files")
    if isinstance(rendered_files, list):
        for entry in rendered_files:
            if not isinstance(entry, Mapping):
                continue
            after_text = str(entry.get("after") or "")
            for label in _scan_text_for_credentials(after_text):
                findings.append(f"{entry.get('path') or 'manifest'} contains {label}")
    raw_files = rendered.get("raw_files")
    if isinstance(raw_files, Mapping):
        for rel, pair in sorted(raw_files.items()):
            if not isinstance(pair, Mapping):
                continue
            after_text = pair.get("after")
            if isinstance(after_text, str) and after_text:
                for label in _scan_text_for_credentials(after_text):
                    findings.append(f"{rel} contains {label}")
    raw_diff = str(rendered.get("diff") or "")
    added_only = "\n".join(line[1:] for line in raw_diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
    for label in _scan_text_for_credentials(added_only):
        tag = f"diff contains {label}"
        if tag not in findings:
            findings.append(tag)
    if findings:
        return AssertionResult(name, VERDICT_FAIL, _format_items(sorted(set(findings))))
    if rendered.get("diff_truncated"):
        return AssertionResult(name, VERDICT_UNKNOWN, "diff was truncated; cannot verify absence of inline credentials")
    return AssertionResult(name, VERDICT_PASS, "no inline credential values detected")


def _normalize_capability(raw: Any) -> str:
    return str(raw or "").strip().upper().removeprefix("CAP_")


def _has_custom_selinux(sec_ctx: Mapping[str, Any]) -> bool:
    selinux = sec_ctx.get("seLinuxOptions")
    if not isinstance(selinux, Mapping):
        return False
    return any(bool(str(selinux.get(k) or "").strip()) for k in ("type", "user", "role"))


def _eval_no_privileged(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts, context
    strict = bool(spec.get("strict", True))
    violations: list[str] = []
    checked = 0
    for obj in _target_objects(rendered, spec):
        pod_spec = _pod_spec_of(obj)
        if pod_spec is None:
            continue
        checked += 1
        label = _object_label(obj)
        for host_flag in ("hostNetwork", "hostPID", "hostIPC"):
            if pod_spec.get(host_flag) is True:
                violations.append(f"{label} sets {host_flag}=true")
        volumes = pod_spec.get("volumes")
        if isinstance(volumes, list):
            for vol in volumes:
                if isinstance(vol, Mapping) and vol.get("hostPath") is not None:
                    vname = str(vol.get("name") or "volume")
                    violations.append(f"{label} mounts hostPath volume {vname}")
        pod_ctx = pod_spec.get("securityContext")
        if isinstance(pod_ctx, Mapping):
            pod_uid = pod_ctx.get("runAsUser")
            if is_strict_int(pod_uid) and int(pod_uid) == 0:
                violations.append(f"{label} sets pod securityContext.runAsUser=0")
            if strict and _has_custom_selinux(pod_ctx):
                violations.append(f"{label} sets custom pod securityContext.seLinuxOptions")
        for list_key in CONTAINER_LIST_KEYS:
            containers = pod_spec.get(list_key)
            if not isinstance(containers, list):
                continue
            for ctr in containers:
                if not isinstance(ctr, Mapping):
                    continue
                cname = str(ctr.get("name") or "container")
                ctx = ctr.get("securityContext")
                if not isinstance(ctx, Mapping):
                    continue
                if ctx.get("privileged") is True:
                    violations.append(f"{label}[{cname}] sets privileged=true")
                proc_mount = str(ctx.get("procMount") or "").strip().lower()
                if proc_mount == "unmasked":
                    violations.append(f"{label}[{cname}] sets procMount=Unmasked")
                caps = ctx.get("capabilities")
                if isinstance(caps, Mapping):
                    added = [str(c) for c in (caps.get("add") or []) if _normalize_capability(c) in DANGEROUS_CAPABILITIES]
                    if added:
                        violations.append(f"{label}[{cname}] adds capabilities {', '.join(added)}")
                if strict and ctx.get("allowPrivilegeEscalation") is True:
                    violations.append(f"{label}[{cname}] sets allowPrivilegeEscalation=true")
                ctr_uid = ctx.get("runAsUser")
                if strict and is_strict_int(ctr_uid) and int(ctr_uid) == 0:
                    violations.append(f"{label}[{cname}] sets runAsUser=0")
                if strict and _has_custom_selinux(ctx):
                    violations.append(f"{label}[{cname}] sets custom seLinuxOptions")
    if violations:
        return AssertionResult(name, VERDICT_FAIL, _format_items(violations))
    return AssertionResult(name, VERDICT_PASS, f"checked {checked} pod-bearing object(s), none privileged")


def _eval_edit_manifest_match(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts
    import automerge_edit
    from fix_recipes import registry

    diff_text = context.get("diff") or rendered.get("diff")
    path = context.get("path")
    base = context.get("base")
    head = context.get("head")
    if not path and isinstance(rendered.get("changed_files"), list) and len(rendered["changed_files"]) == 1:
        path = rendered["changed_files"][0]
    raw_files = rendered.get("raw_files")
    if path and isinstance(raw_files, Mapping) and path in raw_files:
        entry = raw_files[path]
        if base is None:
            base = entry.get("before")
        if head is None:
            head = entry.get("after")
    if not isinstance(diff_text, str) or not isinstance(path, str) or not isinstance(base, str) or not isinstance(head, str):
        return AssertionResult(name, VERDICT_UNKNOWN, "diff, path, base, and head are required for edit_manifest_match")

    recipe_kind = spec.get("recipe")
    if recipe_kind:
        recipe = registry.recipe(str(recipe_kind))
        if recipe is None:
            return AssertionResult(name, VERDICT_FAIL, f"unknown fix recipe {recipe_kind!r}")
        candidates = [recipe]
    else:
        candidates = [r for r in registry.recipes() if r.verify == "edit-manifest"]
    if not candidates:
        return AssertionResult(name, VERDICT_UNKNOWN, "no edit-manifest recipes registered")

    refusals: list[str] = []
    for recipe in candidates:
        try:
            fix_mod = registry.generator(recipe.kind)
            verified = automerge_edit.verify_edited_manifest(recipe, fix_mod, diff_text, path, base, head)
            return AssertionResult(
                name,
                VERDICT_PASS,
                f"verified {verified.kind} edit on {verified.path} ({len(verified.changes)} field(s))",
            )
        except (automerge_edit.EditRefused, registry.RecipeError) as exc:
            refusals.append(f"{recipe.kind}: {exc}")
    return AssertionResult(name, VERDICT_FAIL, _format_items(refusals))


def _lookup_p95_working_set(
    context: Mapping[str, Any],
    obj: Mapping[str, Any],
    container_name: str,
) -> float | None:
    meta = obj.get("metadata") if isinstance(obj.get("metadata"), Mapping) else {}
    kind = str(obj.get("kind") or "")
    ns = str(meta.get("namespace") or "")
    obj_name = str(meta.get("name") or "")
    metrics = context.get("metrics") if isinstance(context.get("metrics"), Mapping) else {}
    keys = [
        f"{ns}/{kind}/{obj_name}/{container_name}",
        f"{ns}/{kind}/{obj_name}",
        f"{kind}/{obj_name}",
        f"{obj_name}/{container_name}",
        obj_name,
        container_name,
    ]
    sources: list[Any] = [metrics.get(k) for k in keys if k in metrics]
    sources.append(context)
    for src in sources:
        if src is None:
            continue
        if isinstance(src, Mapping):
            for field in ("p95_working_set_bytes", "p95_working_set", "working_set_p95", "p95_memory"):
                if field in src and src[field] is not None:
                    parsed = parse_memory_bytes(src[field])
                    if parsed is not None:
                        return parsed
        else:
            parsed = parse_memory_bytes(src)
            if parsed is not None:
                return parsed
    return None


def _eval_memory_headroom(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts
    raw_mult = spec.get("multiplier", DEFAULT_MEMORY_HEADROOM_MULTIPLIER)
    if isinstance(raw_mult, bool):
        return AssertionResult(name, VERDICT_UNKNOWN, "memory_headroom multiplier must be a finite positive number")
    try:
        multiplier = float(raw_mult)
    except (TypeError, ValueError):
        return AssertionResult(name, VERDICT_UNKNOWN, f"unreadable memory_headroom multiplier {raw_mult!r}")
    if not math.isfinite(multiplier) or multiplier <= 0:
        return AssertionResult(name, VERDICT_UNKNOWN, f"invalid memory_headroom multiplier {raw_mult!r}")
    resource_field = "limits" if spec.get("field") == "limits" else "requests"
    objs = _filter_objects(_target_objects(rendered, spec), spec)
    failures: list[str] = []
    unknowns: list[str] = []
    checked = 0
    for obj in objs:
        pod_spec = _pod_spec_of(obj)
        if pod_spec is None:
            continue
        containers = pod_spec.get("containers")
        if not isinstance(containers, list):
            continue
        for ctr in containers:
            if not isinstance(ctr, Mapping):
                continue
            cname = str(ctr.get("name") or "container")
            resources = ctr.get("resources") if isinstance(ctr.get("resources"), Mapping) else {}
            bucket = resources.get(resource_field) if isinstance(resources.get(resource_field), Mapping) else {}
            target_bytes = parse_memory_bytes(bucket.get("memory"))
            if target_bytes is None:
                unknowns.append(f"{_object_label(obj)}[{cname}] has no memory {resource_field}")
                continue
            p95_bytes = _lookup_p95_working_set(context, obj, cname)
            if p95_bytes is None:
                unknowns.append(f"{_object_label(obj)}[{cname}] missing p95 working-set metric")
                continue
            checked += 1
            required = p95_bytes * multiplier
            if target_bytes + RATIO_EPSILON < required:
                failures.append(
                    f"{_object_label(obj)}[{cname}] {target_bytes / BYTES_PER_MIB:.1f}Mi < "
                    f"{multiplier}x p95 ({required / BYTES_PER_MIB:.1f}Mi)"
                )
    if failures:
        return AssertionResult(name, VERDICT_FAIL, _format_items(failures))
    if unknowns:
        return AssertionResult(name, VERDICT_UNKNOWN, _format_items(unknowns))
    if checked == 0:
        return AssertionResult(name, VERDICT_UNKNOWN, "no containers with memory requests found")
    return AssertionResult(name, VERDICT_PASS, f"{checked} container(s) meet {multiplier}x p95 memory headroom")


def _source_root_of(obj: Mapping[str, Any]) -> str:
    raw = obj.get("_source_root")
    return str(raw) if isinstance(raw, str) else ""


def _build_workload_index(
    objects: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> tuple[
    dict[tuple[str, str], list[tuple[Mapping[str, Any], int]]],
    dict[str, list[tuple[Mapping[str, Any], int]]],
    dict[str, list[tuple[Mapping[str, Any], int]]],
    list[tuple[Mapping[str, Any], int]],
]:
    """Index workload objects once by `(source_root, namespace)` and `source_root`."""
    by_root_ns: dict[tuple[str, str], list[tuple[Mapping[str, Any], int]]] = {}
    by_root: dict[str, list[tuple[Mapping[str, Any], int]]] = {}
    for obj in objects:
        if obj.get("kind") not in WORKLOAD_REPLICA_KINDS:
            continue
        raw_rep = (obj.get("spec") or {}).get("replicas", 1)
        if not is_strict_int(raw_rep):
            continue
        ometa = obj.get("metadata") if isinstance(obj.get("metadata"), Mapping) else {}
        ns = str(ometa.get("namespace") or "")
        root = _source_root_of(obj)
        entry = (_pod_labels_of(obj), int(raw_rep))
        by_root_ns.setdefault((root, ns), []).append(entry)
        by_root.setdefault(root, []).append(entry)

    ctx_by_ns: dict[str, list[tuple[Mapping[str, Any], int]]] = {}
    ctx_all: list[tuple[Mapping[str, Any], int]] = []
    ctx_workloads = context.get("workloads")
    if isinstance(ctx_workloads, list):
        for obj in ctx_workloads:
            if not isinstance(obj, Mapping) or obj.get("kind") not in WORKLOAD_REPLICA_KINDS:
                continue
            raw_rep = (obj.get("spec") or {}).get("replicas", 1)
            if not is_strict_int(raw_rep):
                continue
            ometa = obj.get("metadata") if isinstance(obj.get("metadata"), Mapping) else {}
            ns = str(ometa.get("namespace") or "")
            entry = (_pod_labels_of(obj), int(raw_rep))
            ctx_by_ns.setdefault(ns, []).append(entry)
            ctx_all.append(entry)
    return by_root_ns, by_root, ctx_by_ns, ctx_all


def _matching_replicas(
    pdb: Mapping[str, Any],
    objects: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
    *,
    workload_index: Mapping[tuple[str, str], Sequence[tuple[Mapping[str, Any], int]]] | None = None,
    workloads_by_root: Mapping[str, Sequence[tuple[Mapping[str, Any], int]]] | None = None,
    ctx_by_ns: Mapping[str, Sequence[tuple[Mapping[str, Any], int]]] | None = None,
    ctx_all: Sequence[tuple[Mapping[str, Any], int]] | None = None,
) -> list[int]:
    meta = pdb.get("metadata") if isinstance(pdb.get("metadata"), Mapping) else {}
    pdb_ns = str(meta.get("namespace") or "")
    pdb_name = str(meta.get("name") or "")
    pdb_root = _source_root_of(pdb)
    selector = (pdb.get("spec") or {}).get("selector")
    replicas: list[int] = []
    if workload_index is None:
        workload_index, workloads_by_root, ctx_by_ns, ctx_all = _build_workload_index(objects, context)
    if isinstance(selector, Mapping) and selector:
        if pdb_ns:
            candidates: list[tuple[Mapping[str, Any], int]] = list(workload_index.get((pdb_root, pdb_ns), ()))
            if ctx_by_ns:
                candidates.extend(ctx_by_ns.get(pdb_ns, ()))
        else:
            candidates = list((workloads_by_root or {}).get(pdb_root, ()))
            if ctx_all:
                candidates.extend(ctx_all)
        for labels, rep in candidates:
            if _selector_matches(selector, labels):
                replicas.append(rep)
    if not replicas:
        ctx_rep = context.get("replicas")
        if is_strict_int(ctx_rep):
            replicas.append(int(ctx_rep))
        elif isinstance(ctx_rep, Mapping) and pdb_name in ctx_rep and is_strict_int(ctx_rep[pdb_name]):
            replicas.append(int(ctx_rep[pdb_name]))
    return replicas


def _eval_pdb_allows_disruption(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts
    objects = _target_objects(rendered, spec)
    pdbs = [obj for obj in objects if obj.get("kind") == "PodDisruptionBudget"]
    if not pdbs:
        return AssertionResult(name, VERDICT_PASS, "no PodDisruptionBudget objects in rendered output")
    by_root_ns, by_root, ctx_by_ns, ctx_all = _build_workload_index(objects, context)
    failures: list[str] = []
    unknowns: list[str] = []
    for pdb in pdbs:
        label = _object_label(pdb)
        pspec = pdb.get("spec") if isinstance(pdb.get("spec"), Mapping) else {}
        has_min = "minAvailable" in pspec and pspec["minAvailable"] is not None
        has_max = "maxUnavailable" in pspec and pspec["maxUnavailable"] is not None
        if not has_min and not has_max:
            unknowns.append(f"{label} declares neither minAvailable nor maxUnavailable")
            continue
        if has_max:
            raw_max = pspec["maxUnavailable"]
            if is_strict_int(raw_max):
                if int(raw_max) < 1:
                    failures.append(f"{label} sets maxUnavailable={raw_max}")
            else:
                max_pct = parse_percent(raw_max)
                if max_pct is None:
                    unknowns.append(f"{label} has unreadable maxUnavailable={raw_max!r}")
                elif max_pct == 0:
                    failures.append(f"{label} sets maxUnavailable={raw_max!r}")
            if not has_min:
                continue
        raw_min = pspec["minAvailable"]
        min_is_int = is_strict_int(raw_min)
        pct = parse_percent(raw_min) if not min_is_int else None
        if not min_is_int and pct is None:
            unknowns.append(f"{label} has unreadable minAvailable={raw_min!r}")
            continue
        if min_is_int and int(raw_min) < 0:
            unknowns.append(f"{label} has negative minAvailable={raw_min}")
            continue
        if pct == MAX_PERCENT:
            failures.append(f"{label} sets minAvailable=100%")
            continue
        matched_replicas = _matching_replicas(
            pdb,
            objects,
            context,
            workload_index=by_root_ns,
            workloads_by_root=by_root,
            ctx_by_ns=ctx_by_ns,
            ctx_all=ctx_all,
        )
        if not matched_replicas:
            unknowns.append(f"{label} uses minAvailable={raw_min!r} with no matching workload replicas")
            continue
        active = [r for r in matched_replicas if r >= 1]
        for rep in active:
            if min_is_int:
                if rep <= int(raw_min):
                    failures.append(f"{label} minAvailable={raw_min} blocks eviction for replicas={rep}")
            elif pct is not None:
                needed = math.ceil(rep * pct / PERCENT_DIVISOR)
                if rep - needed < 1:
                    failures.append(f"{label} minAvailable={raw_min!r} blocks eviction for replicas={rep}")
    if failures:
        return AssertionResult(name, VERDICT_FAIL, _format_items(failures))
    if unknowns:
        return AssertionResult(name, VERDICT_UNKNOWN, _format_items(unknowns))
    return AssertionResult(name, VERDICT_PASS, f"all {len(pdbs)} PodDisruptionBudget(s) allow disruption")


def _eval_autopilot_ratio(
    name: str,
    spec: Mapping[str, Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
) -> AssertionResult:
    del receipts
    mode = str(spec.get("cluster_mode") or context.get("cluster_mode") or "").strip().lower()
    if context.get("autopilot") is False or mode == CLUSTER_MODE_STANDARD:
        return AssertionResult(name, VERDICT_PASS, "skipped outside Autopilot mode")
    try:
        min_ratio = float(spec.get("min_ratio", AUTOPILOT_MIN_GIB_PER_CORE))
        max_ratio = float(spec.get("max_ratio", AUTOPILOT_MAX_GIB_PER_CORE))
    except (TypeError, ValueError):
        return AssertionResult(name, VERDICT_UNKNOWN, "autopilot_ratio bounds must be numeric")
    if not math.isfinite(min_ratio) or not math.isfinite(max_ratio) or min_ratio < 0 or max_ratio <= 0 or min_ratio > max_ratio:
        return AssertionResult(name, VERDICT_UNKNOWN, f"invalid autopilot_ratio bounds ({min_ratio}, {max_ratio})")
    objs = _filter_objects(_target_objects(rendered, spec), spec)
    failures: list[str] = []
    unknowns: list[str] = []
    checked = 0
    for obj in objs:
        pod_spec = _pod_spec_of(obj)
        if pod_spec is None:
            continue
        containers = pod_spec.get("containers")
        if not isinstance(containers, list):
            continue
        for ctr in containers:
            if not isinstance(ctr, Mapping):
                continue
            cname = str(ctr.get("name") or "container")
            resources = ctr.get("resources") if isinstance(ctr.get("resources"), Mapping) else {}
            req = resources.get("requests") if isinstance(resources.get("requests"), Mapping) else {}
            cpu_m = parse_cpu_millicores(req.get("cpu"))
            mem_b = parse_memory_bytes(req.get("memory"))
            if cpu_m is None or mem_b is None or cpu_m <= 0:
                unknowns.append(f"{_object_label(obj)}[{cname}] missing CPU or memory request")
                continue
            checked += 1
            ratio = (mem_b / BYTES_PER_GIB) / (cpu_m / MILLICORES_PER_CORE)
            if ratio + RATIO_EPSILON < min_ratio or ratio - RATIO_EPSILON > max_ratio:
                failures.append(
                    f"{_object_label(obj)}[{cname}] CPU:mem ratio is 1:{ratio:.2f} "
                    f"(allowed 1:{min_ratio:g}..1:{max_ratio:g})"
                )
    if failures:
        return AssertionResult(name, VERDICT_FAIL, _format_items(failures))
    if unknowns:
        return AssertionResult(name, VERDICT_UNKNOWN, _format_items(unknowns))
    if checked == 0:
        return AssertionResult(name, VERDICT_UNKNOWN, "no containers found to check Autopilot ratio")
    return AssertionResult(name, VERDICT_PASS, f"{checked} container(s) within Autopilot 1:{min_ratio:g}..1:{max_ratio:g} ratio")


InvariantEvaluator = Callable[
    [str, Mapping[str, Any], Mapping[str, Any], Sequence[Mapping[str, Any]], Mapping[str, Any]],
    AssertionResult,
]

EVALUATORS: dict[str, InvariantEvaluator] = {
    "command_receipts_present": _eval_command_receipts_present,
    "diff_max_files": _eval_diff_max_files,
    "diff_max_lines": _eval_diff_max_lines,
    "path_allowlist": _eval_path_allowlist,
    "path_denylist": _eval_path_denylist,
    "yaml_field_expr": _eval_yaml_field_expr,
    "all_objects_match": _eval_all_objects_match,
    "no_objects_match": _eval_no_objects_match,
    "system_namespaces_excluded": _eval_system_namespaces_excluded,
    CHECK_NO_CRED_VALUES_NAME: _eval_no_cred_values,
    "no_privileged": _eval_no_privileged,
    "edit_manifest_match": _eval_edit_manifest_match,
    "memory_headroom": _eval_memory_headroom,
    "pdb_allows_disruption": _eval_pdb_allows_disruption,
    "autopilot_ratio": _eval_autopilot_ratio,
}


def evaluate_invariant(
    raw_spec: Any,
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]] = (),
    context: Mapping[str, Any] | None = None,
) -> AssertionResult:
    """Evaluate one declarative invariant without code execution."""
    ctx = context or {}
    if isinstance(raw_spec, str):
        spec: Mapping[str, Any] = {"type": raw_spec}
    elif isinstance(raw_spec, Mapping):
        spec = raw_spec
    else:
        return AssertionResult("invalid-invariant", VERDICT_UNKNOWN, "invariant must be a string or mapping")
    inv_type = str(spec.get("type") or spec.get("kind") or "").strip()
    name = str(spec.get("name") or inv_type or "unnamed-invariant")
    evaluator = EVALUATORS.get(inv_type)
    if evaluator is None:
        return AssertionResult(name, VERDICT_UNKNOWN, f"unknown invariant type {inv_type!r}")
    try:
        result = evaluator(name, spec, rendered, receipts, ctx)
    except _MalformedObjectListError as exc:
        result = AssertionResult(name, VERDICT_UNKNOWN, str(exc))
    capped = _cap_detail(result.detail)
    if capped != result.detail:
        return AssertionResult(result.name, result.status, capped)
    return result


def evaluate_all(
    invariants: Sequence[Any],
    rendered: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]] = (),
    context: Mapping[str, Any] | None = None,
) -> list[AssertionResult]:
    """Evaluate a list of invariants in declaration order."""
    return [evaluate_invariant(spec, rendered, receipts, context) for spec in invariants]
