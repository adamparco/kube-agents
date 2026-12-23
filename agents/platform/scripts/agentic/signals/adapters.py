"""Declarative YAML adapter loader and signal normalization engine."""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

import yaml
from agentic.signals.schema import (
    ADAPTER_SCHEMA,
    DEFAULT_SOURCE_LABEL,
    EXTERNAL_KEYS,
    MAX_DEDUPE_ID_LEN,
    MAX_EXCERPT_LEN,
    MAX_LABEL_KEY_LEN,
    MAX_CHANGED_FILES,
    MAX_LABEL_VALUE_LEN,
    MAX_REASON_LEN,
    MAX_SUMMARY_LEN,
    MAX_TARGET_FIELD_LEN,
    MAX_TITLE_LEN,
    MAX_URL_LEN,
    SEVERITY_UNKNOWN,
    SIGNAL_SCHEMA,
    STATE_FIRING,
    TARGET_KEYS,
    VALID_KINDS,
    VALID_SEVERITIES,
    VALID_STATES,
    compute_episode_key,
    compute_fold_key,
    compute_signal_id,
    empty_owner,
    normalize_timestamp,
    sanitize_text,
    sha256_hex,
    strip_reserved_labels,
    to_dns_label,
    utc_now_iso,
)

BUILTIN_ADAPTERS_DIR = Path(__file__).resolve().parent / "adapters"
YAML_SUFFIX = ".yaml"
ADAPTER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\Z")
INLINE_TEMPLATE_RE = re.compile(r"\{\{([^{}]+)\}\}")
PATH_SEGMENT_RE = re.compile(
    r"""
    (?:\[\s*(?P<star>\*)\s*\])
    |(?:\[\s*(?P<index>-?\d+)\s*\])
    |(?:\[\s*['"](?P<quoted>[^'"]+)['"]\s*\])
    |(?:^|\.)(?P<ident>[^.\[\]]+)
    """,
    re.VERBOSE,
)

ROOT_PREFIX = "$root"
ITEM_PREFIX = "$item"
META_PREFIX = "$meta"
SOURCE_TOKEN = "$source"
PREFIX_DOT = "."
DEFAULT_FAN_OUT_MODE = "fan_out"
FAN_OUT_MODE_GROUP = "group"
VALID_FAN_OUT_MODES = frozenset({DEFAULT_FAN_OUT_MODE, FAN_OUT_MODE_GROUP})
DEFAULT_MAX_FAN_OUT_ITEMS = 100
MAX_FAN_OUT_ITEMS_CEILING = 1000
DEFAULT_GROUP_SUMMARY_LIMIT = 10
DEFAULT_GROUP_JOIN = "; "
DEFAULT_KIND = "alert"
DEFAULT_SNAPSHOT_SPEC = "alert-default"
DRIFT_SNAPSHOT_SPEC = "drift-default"
NODE_SNAPSHOT_SPEC = "node-failure"
POD_SNAPSHOT_SPEC = "pod-failure"
KIND_DRIFT = "drift"
TARGET_KIND_NODE = "node"
DEFAULT_KV_SEPARATOR = ","
DEFAULT_KV_ASSIGN = ":"
DEFAULT_LABEL_FALLBACK_VALUE = "true"
BASE64_PAD_MOD = 4
BASE64_PAD_CHAR = "="
TEMPLATE_PIPE_SEPARATOR = "|"
STRING_QUOTES = ("'", '"')
MAX_ENVELOPE_DEPTH = 3


class AdapterError(ValueError):
    """Raised when an adapter definition or input payload cannot be processed."""


def _adapter_search_dirs(extra_dirs: list[Path] | tuple[Path, ...] | None = None) -> list[Path]:
    dirs: list[Path] = []
    if extra_dirs:
        dirs.extend(Path(entry) for entry in extra_dirs)
    dirs.append(BUILTIN_ADAPTERS_DIR)
    return dirs


def _read_yaml_mapping(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AdapterError(f"failed to read adapter {path.name!r}") from exc
    except yaml.YAMLError as exc:
        raise AdapterError(f"failed to parse adapter {path.name!r}: invalid YAML") from exc
    if not isinstance(raw, dict):
        raise AdapterError(f"adapter {path.name!r} must contain a YAML mapping")
    schema = raw.get("schema")
    if schema is not None and schema != ADAPTER_SCHEMA:
        raise AdapterError(f"adapter {path.name!r} has unsupported schema")
    return raw


def list_adapters(
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
) -> list[dict[str, str]]:
    """Return metadata for every discoverable signal adapter."""
    seen: dict[str, dict[str, str]] = {}
    for directory in _adapter_search_dirs(extra_dirs):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob(f"*{YAML_SUFFIX}")):
            spec = _read_yaml_mapping(path)
            name = str(spec.get("name") or path.stem)
            if name in seen:
                continue
            seen[name] = {
                "name": name,
                "description": str(spec.get("description", "")),
                "default_kind": str(spec.get("default_kind", DEFAULT_KIND)),
                "default_snapshot_spec": str(
                    spec.get("default_snapshot_spec", DEFAULT_SNAPSHOT_SPEC)
                ),
                "path": str(path),
            }
    return [seen[key] for key in sorted(seen)]


def resolve_adapter_path(
    name_or_path: str,
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
    *,
    allow_path: bool = False,
) -> Path:
    """Resolve an adapter bare name (or explicit file path when allow_path=True)."""
    candidate_text = (name_or_path or "").strip()
    if not candidate_text:
        raise AdapterError("adapter name is required")
    is_path_like = (
        "/" in candidate_text
        or "\\" in candidate_text
        or ".." in candidate_text
        or candidate_text.endswith(YAML_SUFFIX)
    )
    if is_path_like:
        if not allow_path:
            raise AdapterError("invalid adapter name")
        path = Path(candidate_text)
        if not path.is_file():
            raise AdapterError(f"adapter file not found: {path.name!r}")
        return path
    if not ADAPTER_NAME_RE.match(candidate_text):
        raise AdapterError("invalid adapter name")
    for directory in _adapter_search_dirs(extra_dirs):
        if not directory.is_dir():
            continue
        root_resolved = directory.resolve()
        path = directory / f"{candidate_text}{YAML_SUFFIX}"
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(root_resolved) and resolved.is_file():
            return resolved
    raise AdapterError(f"unknown adapter: {candidate_text!r}")


def load_adapter(
    name_or_path: str,
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
    *,
    allow_path: bool = False,
) -> dict[str, Any]:
    """Load an adapter YAML by bare name (or explicit file path when allow_path=True)."""
    path = resolve_adapter_path(name_or_path, extra_dirs=extra_dirs, allow_path=allow_path)
    candidate_text = (name_or_path or "").strip()
    spec = _read_yaml_mapping(path)
    default_name = (
        path.stem
        if (
            allow_path
            and (
                "/" in candidate_text
                or "\\" in candidate_text
                or candidate_text.endswith(YAML_SUFFIX)
            )
        )
        else candidate_text
    )
    spec.setdefault("name", default_name)
    return spec


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _step_value(current: Any, token: re.Match[str]) -> Any:
    if current is None:
        return None
    if token.group("star") is not None:
        if isinstance(current, list):
            return current
        return None
    if token.group("index") is not None:
        idx = int(token.group("index"))
        if isinstance(current, list) and -len(current) <= idx < len(current):
            return current[idx]
        return None
    key = token.group("quoted") if token.group("quoted") is not None else token.group("ident")
    if isinstance(current, dict):
        return current.get(key)
    if isinstance(current, list) and key is not None:
        projected = [
            entry.get(key)
            for entry in current
            if isinstance(entry, dict) and entry.get(key) is not None
        ]
        return projected or None
    return None


def extract_path(
    path: str,
    item: Any,
    root: Any,
    meta: dict[str, Any],
    source: str,
) -> Any:
    """Resolve a dot/bracket path against item, $root, $meta, or $source."""
    expr = path.strip()
    if not expr:
        return None
    if expr == SOURCE_TOKEN:
        return source
    if expr == ROOT_PREFIX:
        return root
    if expr == ITEM_PREFIX:
        return item
    if expr == META_PREFIX:
        return meta
    if expr.startswith((ROOT_PREFIX + PREFIX_DOT, ROOT_PREFIX + "[")):
        current = root
        expr = expr[len(ROOT_PREFIX) :].lstrip(PREFIX_DOT)
    elif expr.startswith((META_PREFIX + PREFIX_DOT, META_PREFIX + "[")):
        current = meta
        expr = expr[len(META_PREFIX) :].lstrip(PREFIX_DOT)
    elif expr.startswith((ITEM_PREFIX + PREFIX_DOT, ITEM_PREFIX + "[")):
        current = item
        expr = expr[len(ITEM_PREFIX) :].lstrip(PREFIX_DOT)
    else:
        current = item
    if not expr:
        return current
    for match in PATH_SEGMENT_RE.finditer(expr):
        current = _step_value(current, match)
        if current is None:
            return None
    return current


def _render_inline_template(
    template: str,
    item: Any,
    root: Any,
    meta: dict[str, Any],
    source: str,
    extra_vars: dict[str, Any] | None = None,
) -> tuple[str, int, int]:
    placeholder_count = 0
    resolved_count = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal placeholder_count, resolved_count
        placeholder_count += 1
        inner = match.group(1)
        for raw_option in inner.split(TEMPLATE_PIPE_SEPARATOR):
            option = raw_option.strip()
            if not option:
                continue
            if (
                len(option) >= len(STRING_QUOTES)
                and option[0] in STRING_QUOTES
                and option[-1] == option[0]
            ):
                resolved_count += 1
                return option[1:-1]
            if extra_vars is not None and option in extra_vars:
                val = extra_vars[option]
            else:
                val = extract_path(option, item, root, meta, source)
            if not _is_empty(val):
                resolved_count += 1
                if isinstance(val, bool):
                    return "true" if val else "false"
                if isinstance(val, (dict, list)):
                    return json.dumps(val, sort_keys=True, separators=(",", ":"))
                return str(val)
        return ""

    rendered = INLINE_TEMPLATE_RE.sub(_replace, template)
    return rendered, placeholder_count, resolved_count


def _apply_value_transforms(value: Any, spec: dict[str, Any]) -> Any:
    if value is None:
        return None
    if spec.get("json_dump") and not isinstance(value, str):
        value = json.dumps(value, sort_keys=True, separators=(",", ":"))
    if isinstance(value, list) and "join" in spec:
        delim = str(spec["join"])
        value = delim.join(str(entry) for entry in value if not _is_empty(entry))
    if isinstance(value, bool):
        text = "true" if value else "false"
        if "map" in spec:
            return _lookup_mapping(text, spec["map"], spec.get("default"))
        return value
    if isinstance(value, str):
        text = value
        if spec.get("strip", False):
            text = text.strip()
        if "regex" in spec:
            regex_cfg = spec["regex"]
            if isinstance(regex_cfg, str):
                pattern, group = regex_cfg, 1
            else:
                pattern = str(regex_cfg.get("pattern", ""))
                group = int(regex_cfg.get("group", 1))
            if pattern:
                found = re.search(pattern, text)
                if found:
                    try:
                        text = found.group(group) or ""
                    except IndexError:
                        text = found.group(0) or ""
                else:
                    text = ""
        if "regex_replace" in spec:
            repls = spec["regex_replace"]
            if isinstance(repls, dict):
                repls = [repls]
            for entry in repls:
                text = re.sub(str(entry.get("pattern", "")), str(entry.get("repl", "")), text)
        if spec.get("lower", False):
            text = text.lower()
        if spec.get("upper", False):
            text = text.upper()
        if "map" in spec:
            return _lookup_mapping(text, spec["map"], spec.get("default"))
        return text
    if "map" in spec:
        return _lookup_mapping(str(value), spec["map"], spec.get("default"))
    return value


def _lookup_mapping(value: str, mapping: Any, default: Any = None) -> Any:
    if not isinstance(mapping, dict):
        return default
    lowered = value.strip().lower()
    for key, mapped in mapping.items():
        if str(key).strip().lower() == lowered:
            return mapped
    return default


def eval_expr(
    expr: Any,
    item: Any,
    root: Any,
    meta: dict[str, Any],
    source: str,
) -> Any:
    """Evaluate a declarative field expression (string, fallback list, or dict)."""
    if expr is None:
        return None
    if isinstance(expr, str):
        return extract_path(expr, item, root, meta, source)
    if isinstance(expr, list):
        for candidate in expr:
            value = eval_expr(candidate, item, root, meta, source)
            if not _is_empty(value):
                return value
        return None
    if not isinstance(expr, dict):
        return expr
    when_cfg = expr.get("when")
    if isinstance(when_cfg, dict):
        cond_val = eval_expr(when_cfg.get("path"), item, root, meta, source)
        cond_text = "" if cond_val is None else str(cond_val).strip().lower()
        if "equals" in when_cfg and cond_text != str(when_cfg["equals"]).strip().lower():
            return None
        if "in" in when_cfg:
            allowed_vals = {str(v).strip().lower() for v in (when_cfg.get("in") or ())}
            if cond_text not in allowed_vals:
                return None
    if "literal" in expr:
        return expr["literal"]
    if "coalesce" in expr:
        value = eval_expr(expr["coalesce"], item, root, meta, source)
    elif "template" in expr:
        resolved_vars: dict[str, Any] = {}
        if isinstance(expr.get("vars"), dict):
            for var_name, var_expr in expr["vars"].items():
                resolved_vars[str(var_name)] = eval_expr(
                    var_expr, item, root, meta, source
                )
        value, placeholder_count, resolved_count = _render_inline_template(
            str(expr["template"]), item, root, meta, source, resolved_vars
        )
        if placeholder_count > 0 and expr.get("require_all", False) and resolved_count < placeholder_count or placeholder_count > 0 and expr.get("empty_if_none", True) and resolved_count == 0:
            value = ""
        if expr.get("empty_if_blank", False) and not value.strip():
            value = ""
    elif "paths" in expr:
        value = eval_expr(expr["paths"], item, root, meta, source)
    elif "path" in expr:
        value = extract_path(str(expr["path"]), item, root, meta, source)
    else:
        value = None
    value = _apply_value_transforms(value, expr)
    if _is_empty(value) and "default" in expr:
        return expr["default"]
    return value


def _extract_string_map(
    spec: Any,
    item: Any,
    root: Any,
    meta: dict[str, Any],
    source: str,
) -> dict[str, str]:
    merged: dict[str, str] = {}
    if spec is None:
        return merged
    if isinstance(spec, str):
        raw = extract_path(spec, item, root, meta, source)
        _merge_mapping(merged, raw)
        return merged
    if isinstance(spec, list):
        for entry in spec:
            _merge_mapping(merged, eval_expr(entry, item, root, meta, source))
        return merged
    if not isinstance(spec, dict):
        return merged
    for path_expr in spec.get("merge", ()):
        _merge_mapping(merged, eval_expr(path_expr, item, root, meta, source))
    kv_cfg = spec.get("kv_tags")
    if isinstance(kv_cfg, dict):
        raw_tags = eval_expr(kv_cfg.get("path"), item, root, meta, source)
        sep = str(kv_cfg.get("separator", DEFAULT_KV_SEPARATOR))
        assign = str(kv_cfg.get("kv_separator", DEFAULT_KV_ASSIGN))
        _merge_kv_tags(merged, raw_tags, sep, assign)
    extra = spec.get("extra")
    if isinstance(extra, dict):
        for key, value_expr in extra.items():
            resolved = eval_expr(value_expr, item, root, meta, source)
            if not _is_empty(resolved):
                val_str = (
                    ("true" if resolved else "false")
                    if isinstance(resolved, bool)
                    else str(resolved)
                )
                clean_k = sanitize_text(key, MAX_LABEL_KEY_LEN)
                if clean_k:
                    merged[clean_k] = sanitize_text(val_str, MAX_LABEL_VALUE_LEN)
    return merged


def _merge_mapping(dest: dict[str, str], raw: Any) -> None:
    if not isinstance(raw, dict):
        return
    for key, value in raw.items():
        if value is None:
            continue
        clean_k = sanitize_text(key, MAX_LABEL_KEY_LEN)
        if not clean_k:
            continue
        if isinstance(value, bool):
            val_str = "true" if value else "false"
        elif isinstance(value, (dict, list)):
            val_str = json.dumps(value, sort_keys=True, separators=(",", ":"))
        else:
            val_str = str(value)
        dest[clean_k] = sanitize_text(val_str, MAX_LABEL_VALUE_LEN)


def _merge_kv_tags(
    dest: dict[str, str], raw_tags: Any, separator: str, assign: str
) -> None:
    if raw_tags is None:
        return
    if isinstance(raw_tags, str):
        tokens = [part.strip() for part in raw_tags.split(separator)]
    elif isinstance(raw_tags, list):
        tokens = [str(part).strip() for part in raw_tags if part is not None]
    else:
        return
    for token in tokens:
        if not token:
            continue
        if assign in token:
            key, val = token.split(assign, 1)
            clean_k = sanitize_text(key, MAX_LABEL_KEY_LEN)
            if clean_k:
                dest[clean_k] = sanitize_text(val, MAX_LABEL_VALUE_LEN)
        else:
            clean_k = sanitize_text(token, MAX_LABEL_KEY_LEN)
            if clean_k:
                dest[clean_k] = DEFAULT_LABEL_FALLBACK_VALUE


def _decode_base64_json(encoded: str) -> Any:
    compact = "".join(encoded.split())
    remainder = len(compact) % BASE64_PAD_MOD
    if remainder:
        compact += BASE64_PAD_CHAR * (BASE64_PAD_MOD - remainder)
    try:
        raw_bytes = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AdapterError("invalid base64 envelope payload") from exc
    text = raw_bytes.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"message": text}


def _unwrap_envelope(
    adapter: dict[str, Any],
    payload: Any,
    source: str,
    meta: dict[str, Any],
    extra_dirs: list[Path] | tuple[Path, ...] | None,
    adapter_loader: Callable[[str], dict[str, Any]] | None = None,
    allowed_delegates: Collection[str] | None = None,
) -> tuple[dict[str, Any], Any, dict[str, Any], str]:
    envelope = adapter.get("envelope")
    if not isinstance(envelope, dict) or not envelope.get("unwrap_base64_json"):
        return adapter, payload, meta, str(adapter.get("name", ""))
    new_meta = dict(meta)
    preserve = envelope.get("preserve_fields")
    if isinstance(preserve, dict):
        for field_name, field_expr in preserve.items():
            val = eval_expr(field_expr, payload, payload, new_meta, source)
            if not _is_empty(val):
                new_meta[str(field_name)] = val
    encoded = eval_expr(envelope["unwrap_base64_json"], payload, payload, new_meta, source)
    if not isinstance(encoded, str) or not encoded.strip():
        raise AdapterError("envelope payload is missing base64 data")
    inner_payload = _decode_base64_json(encoded)
    delegate_name = ""
    delegate_path = envelope.get("delegate_adapter_path")
    if delegate_path:
        raw_delegate = eval_expr(delegate_path, payload, payload, new_meta, source)
        if isinstance(raw_delegate, str) and raw_delegate.strip():
            delegate_name = raw_delegate.strip()
    outer_name = str(adapter.get("name", ""))
    fetch = adapter_loader or (
        lambda name: load_adapter(name, extra_dirs=extra_dirs, allow_path=False)
    )
    if delegate_name:
        if not ADAPTER_NAME_RE.match(delegate_name):
            raise AdapterError("invalid delegated adapter name")
        if allowed_delegates is not None and delegate_name not in allowed_delegates:
            raise AdapterError(f"delegated adapter is not allowed: {delegate_name!r}")
        inner_adapter = fetch(delegate_name)
        new_meta["envelope_adapter"] = outer_name
        return inner_adapter, inner_payload, new_meta, str(inner_adapter.get("name", delegate_name))
    fallback_name = str(envelope.get("fallback_adapter", "generic")).strip()
    if not ADAPTER_NAME_RE.match(fallback_name):
        raise AdapterError("invalid fallback adapter name")
    inner_adapter = fetch(fallback_name)
    new_meta["envelope_adapter"] = outer_name
    return inner_adapter, inner_payload, new_meta, outer_name


def _normalize_single(
    adapter: dict[str, Any],
    reported_adapter: str,
    item: Any,
    root: Any,
    meta: dict[str, Any],
    source: str,
    received_at: str,
    nonce: str,
) -> dict[str, Any]:
    fields = adapter.get("fields")
    if not isinstance(fields, dict):
        fields = {}
    labels = _extract_string_map(fields.get("labels"), item, root, meta, source)
    annotations = _extract_string_map(fields.get("annotations"), item, root, meta, source)
    if meta.get("envelope_adapter"):
        annotations.setdefault("signal.envelope_adapter", str(meta["envelope_adapter"]))
    if meta.get("message_id"):
        annotations.setdefault("pubsub.message_id", sanitize_text(meta["message_id"], MAX_LABEL_VALUE_LEN))
    if meta.get("subscription"):
        annotations.setdefault(
            "pubsub.subscription", sanitize_text(meta["subscription"], MAX_LABEL_VALUE_LEN)
        )
    if isinstance(meta.get("attributes"), dict):
        for attr_k, attr_v in meta["attributes"].items():
            clean_k = sanitize_text(attr_k, MAX_LABEL_KEY_LEN)
            if clean_k and clean_k not in labels:
                labels[clean_k] = sanitize_text(attr_v, MAX_LABEL_VALUE_LEN)
    labels = strip_reserved_labels(labels)

    # Expose parsed labels/annotations inside $meta so severity/state/target can reference kv tags.
    enriched_meta = dict(meta)
    enriched_meta["labels"] = labels
    enriched_meta["annotations"] = annotations

    default_kind = str(adapter.get("default_kind", DEFAULT_KIND))
    raw_kind = eval_expr(fields.get("kind"), item, root, enriched_meta, source)
    kind_candidate = str(raw_kind).strip().lower() if not _is_empty(raw_kind) else default_kind
    kind_map = adapter.get("kind_map")
    if isinstance(kind_map, dict):
        kind_candidate = str(_lookup_mapping(kind_candidate, kind_map, kind_candidate)).lower()
    kind = kind_candidate if kind_candidate in VALID_KINDS else default_kind
    if kind not in VALID_KINDS:
        kind = DEFAULT_KIND

    default_state = str(adapter.get("default_state", STATE_FIRING))
    raw_state = eval_expr(fields.get("state"), item, root, enriched_meta, source)
    if isinstance(raw_state, bool):
        state_str = "true" if raw_state else "false"
    else:
        state_str = str(raw_state).strip().lower() if not _is_empty(raw_state) else ""
    state_map = adapter.get("state_map")
    if state_str and isinstance(state_map, dict):
        state_str = str(_lookup_mapping(state_str, state_map, state_str)).lower()
    state = state_str if state_str in VALID_STATES else default_state
    if state not in VALID_STATES:
        state = STATE_FIRING

    default_severity = str(adapter.get("default_severity", SEVERITY_UNKNOWN))
    raw_sev = eval_expr(fields.get("severity"), item, root, enriched_meta, source)
    sev_str = str(raw_sev).strip().lower() if not _is_empty(raw_sev) else ""
    severity_map = adapter.get("severity_map")
    if sev_str and isinstance(severity_map, dict):
        sev_str = str(_lookup_mapping(sev_str, severity_map, sev_str)).lower()
    severity = sev_str if sev_str in VALID_SEVERITIES else default_severity
    if severity not in VALID_SEVERITIES:
        severity = SEVERITY_UNKNOWN

    target_spec = fields.get("target") if isinstance(fields.get("target"), dict) else {}
    target: dict[str, str] = {}
    for key in TARGET_KEYS:
        val = eval_expr(target_spec.get(key), item, root, enriched_meta, source)
        target[key] = sanitize_text(val, MAX_TARGET_FIELD_LEN)

    external_spec = fields.get("external") if isinstance(fields.get("external"), dict) else {}
    external: dict[str, str] = {}
    for key in EXTERNAL_KEYS:
        limit = MAX_URL_LEN if key == "url" else MAX_DEDUPE_ID_LEN
        val = eval_expr(external_spec.get(key), item, root, enriched_meta, source)
        external[key] = sanitize_text(val, limit)

    raw_title = eval_expr(fields.get("title"), item, root, enriched_meta, source)
    title = sanitize_text(raw_title, MAX_TITLE_LEN)
    raw_summary = eval_expr(fields.get("summary"), item, root, enriched_meta, source)
    summary = sanitize_text(raw_summary, MAX_SUMMARY_LEN)
    if not title and summary:
        title = sanitize_text(summary, MAX_TITLE_LEN)
    if not title:
        title = sanitize_text(f"{reported_adapter} {kind} from {source}", MAX_TITLE_LEN)
    raw_reason = eval_expr(fields.get("reason"), item, root, enriched_meta, source)
    reason = sanitize_text(raw_reason, MAX_REASON_LEN)

    raw_started = eval_expr(fields.get("started_at"), item, root, enriched_meta, source)
    started_at = normalize_timestamp(raw_started, fallback="")
    if not started_at and meta.get("publish_time"):
        started_at = normalize_timestamp(meta["publish_time"], fallback="")
    if not started_at:
        started_at = received_at

    raw_dedupe = eval_expr(fields.get("dedupe_id"), item, root, enriched_meta, source)
    dedupe_id = sanitize_text(raw_dedupe, MAX_DEDUPE_ID_LEN)
    if not dedupe_id and meta.get("message_id"):
        dedupe_id = sanitize_text(meta["message_id"], MAX_DEDUPE_ID_LEN)
    if not dedupe_id:
        fallback_seed = json.dumps(
            {"title": title, "reason": reason, "target": target},
            sort_keys=True,
            separators=(",", ":"),
        )
        dedupe_id = sha256_hex(fallback_seed)[:MAX_DEDUPE_ID_LEN]

    raw_excerpt = eval_expr(fields.get("untrusted_excerpt"), item, root, enriched_meta, source)
    if _is_empty(raw_excerpt):
        raw_excerpt = json.dumps(item, sort_keys=True, separators=(",", ":"))
    elif not isinstance(raw_excerpt, str):
        raw_excerpt = json.dumps(raw_excerpt, sort_keys=True, separators=(",", ":"))
    untrusted_excerpt = sanitize_text(raw_excerpt, MAX_EXCERPT_LEN)

    episode_key = compute_episode_key(kind, source, dedupe_id)
    fold_key = compute_fold_key(target)
    signal_id = compute_signal_id(episode_key, state, started_at, received_at, nonce=nonce)
    signal: dict[str, Any] = {
        "schema": SIGNAL_SCHEMA,
        "signal_id": signal_id,
        "kind": kind,
        "source": source,
        "adapter": reported_adapter,
        "state": state,
        "severity": severity,
        "dedupe_id": dedupe_id,
        "episode_key": episode_key,
        "fold_key": fold_key,
        "title": title,
        "summary": summary,
        "reason": reason,
        "started_at": started_at,
        "received_at": received_at,
        "target": target,
        "labels": labels,
        "annotations": annotations,
        "owner": empty_owner(),
        "external": external,
        "snapshot_ref": "",
        "untrusted_excerpt": untrusted_excerpt,
    }
    if "changed_files" in fields:
        raw_cf = eval_expr(fields.get("changed_files"), item, root, enriched_meta, source)
        if isinstance(raw_cf, (list, tuple)):
            cf_list = [
                sanitize_text(entry, MAX_LABEL_VALUE_LEN)
                for entry in raw_cf[:MAX_CHANGED_FILES]
                if isinstance(entry, str) and entry.strip()
            ]
            signal["changed_files"] = [p for p in cf_list if p]
        elif isinstance(raw_cf, str) and raw_cf.strip():
            parts = [sanitize_text(p, MAX_LABEL_VALUE_LEN) for p in raw_cf.split(",")[:MAX_CHANGED_FILES]]
            signal["changed_files"] = [p for p in parts if p]
    return signal


def _group_signals(
    signals: list[dict[str, Any]],
    adapter: dict[str, Any],
    root: Any,
    meta: dict[str, Any],
    source: str,
) -> list[dict[str, Any]]:
    if len(signals) <= 1:
        return signals
    primary = dict(signals[0])
    primary["labels"] = dict(primary["labels"])
    primary["labels"]["grouped_count"] = str(len(signals))
    group_cfg = adapter.get("fan_out", {})
    group_dedupe_expr = group_cfg.get("group_dedupe_id")
    if group_dedupe_expr:
        resolved = eval_expr(group_dedupe_expr, root, root, meta, source)
        cleaned = sanitize_text(resolved, MAX_DEDUPE_ID_LEN)
        if cleaned:
            primary["dedupe_id"] = cleaned
            primary["episode_key"] = compute_episode_key(
                primary["kind"], source, cleaned
            )
    titles = [sig["title"] for sig in signals[:DEFAULT_GROUP_SUMMARY_LIMIT] if sig.get("title")]
    primary["title"] = sanitize_text(
        f"[{len(signals)} grouped] {primary['title']}", MAX_TITLE_LEN
    )
    primary["summary"] = sanitize_text(DEFAULT_GROUP_JOIN.join(titles), MAX_SUMMARY_LEN)
    return [primary]


def _effective_max_items(configured: Any, override: int | None) -> int:
    raw = configured if override is None else override
    if isinstance(raw, bool):
        raise AdapterError("max_items must be an integer >= 1")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise AdapterError("max_items must be an integer >= 1") from exc
    if val < 1:
        raise AdapterError("max_items must be at least 1")
    return min(val, MAX_FAN_OUT_ITEMS_CEILING)


def normalize_payload_with_meta(
    adapter: dict[str, Any],
    payload: Any,
    *,
    source: str,
    received_at: str | None = None,
    fan_out_mode: str | None = None,
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
    max_items: int | None = None,
    adapter_loader: Callable[[str], dict[str, Any]] | None = None,
    allowed_delegates: Collection[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Normalize a raw JSON payload and return (signals, {'dropped_count': ...})."""
    if not isinstance(payload, (dict, list)):
        raise AdapterError("signal payload must be a JSON object or array")
    clean_source = to_dns_label(source, DEFAULT_SOURCE_LABEL)
    stamp = received_at or utc_now_iso()
    meta: dict[str, Any] = {}
    active_adapter = adapter
    active_payload = payload
    reported_adapter = str(adapter.get("name", ""))
    for _ in range(MAX_ENVELOPE_DEPTH):
        envelope = active_adapter.get("envelope")
        if not isinstance(envelope, dict) or not envelope.get("unwrap_base64_json"):
            break
        active_adapter, active_payload, meta, reported_adapter = _unwrap_envelope(
            active_adapter,
            active_payload,
            clean_source,
            meta,
            extra_dirs,
            adapter_loader=adapter_loader,
            allowed_delegates=allowed_delegates,
        )
    else:
        envelope = active_adapter.get("envelope")
        if isinstance(envelope, dict) and envelope.get("unwrap_base64_json"):
            raise AdapterError("envelope nesting depth exceeded")
    if not isinstance(active_payload, (dict, list)):
        raise AdapterError("unwrapped signal payload must be a JSON object or array")

    fan_out = active_adapter.get("fan_out")
    if isinstance(fan_out, dict) and fan_out.get("path"):
        mode = fan_out_mode or str(fan_out.get("mode", DEFAULT_FAN_OUT_MODE))
        if mode not in VALID_FAN_OUT_MODES:
            raise AdapterError(f"unsupported fan_out mode: {mode!r}")
        limit = _effective_max_items(
            fan_out.get("max_items", DEFAULT_MAX_FAN_OUT_ITEMS), max_items
        )
        raw_items = extract_path(
            str(fan_out["path"]), active_payload, active_payload, meta, clean_source
        )
        if isinstance(raw_items, list) and raw_items:
            sliced = raw_items[:limit]
            dropped_count = max(0, len(raw_items) - limit)
            signals = [
                _normalize_single(
                    active_adapter,
                    reported_adapter,
                    entry,
                    active_payload,
                    meta,
                    clean_source,
                    stamp,
                    nonce=str(idx),
                )
                for idx, entry in enumerate(sliced)
            ]
            if mode == FAN_OUT_MODE_GROUP:
                signals = _group_signals(
                    signals, active_adapter, active_payload, meta, clean_source
                )
            return signals, {"dropped_count": dropped_count, "raw_item_count": len(raw_items)}
        if fan_out.get("fallback_to_root", True):
            return (
                [
                    _normalize_single(
                        active_adapter,
                        reported_adapter,
                        active_payload,
                        active_payload,
                        meta,
                        clean_source,
                        stamp,
                        nonce="0",
                    )
                ],
                {"dropped_count": 0, "raw_item_count": 1},
            )
        return [], {"dropped_count": 0, "raw_item_count": 0}

    if isinstance(active_payload, list):
        limit = _effective_max_items(DEFAULT_MAX_FAN_OUT_ITEMS, max_items)
        sliced = active_payload[:limit]
        dropped_count = max(0, len(active_payload) - limit)
        return (
            [
                _normalize_single(
                    active_adapter,
                    reported_adapter,
                    entry,
                    {"items": active_payload},
                    meta,
                    clean_source,
                    stamp,
                    nonce=str(idx),
                )
                for idx, entry in enumerate(sliced)
            ],
            {"dropped_count": dropped_count, "raw_item_count": len(active_payload)},
        )

    return (
        [
            _normalize_single(
                active_adapter,
                reported_adapter,
                active_payload,
                active_payload,
                meta,
                clean_source,
                stamp,
                nonce="0",
            )
        ],
        {"dropped_count": 0, "raw_item_count": 1},
    )


def normalize_payload(
    adapter: dict[str, Any],
    payload: Any,
    *,
    source: str,
    received_at: str | None = None,
    fan_out_mode: str | None = None,
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
    max_items: int | None = None,
    adapter_loader: Callable[[str], dict[str, Any]] | None = None,
    allowed_delegates: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Normalize a raw JSON payload into one or more kube-agents.signal/v1 dicts."""
    signals, _ = normalize_payload_with_meta(
        adapter,
        payload,
        source=source,
        received_at=received_at,
        fan_out_mode=fan_out_mode,
        extra_dirs=extra_dirs,
        max_items=max_items,
        adapter_loader=adapter_loader,
        allowed_delegates=allowed_delegates,
    )
    return signals


def select_snapshot_spec(adapter: dict[str, Any], signal: dict[str, Any]) -> str:
    """Choose the snapshot spec name for a normalized signal."""
    rules = adapter.get("snapshot_rules")
    if isinstance(rules, list):
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            field_path = str(rule.get("field", ""))
            spec_name = str(rule.get("spec", ""))
            if not field_path or not spec_name:
                continue
            value = extract_path(field_path, signal, signal, {}, str(signal.get("source", "")))
            text = "" if value is None else str(value)
            if "equals" in rule and text.lower() == str(rule["equals"]).lower():
                return spec_name
            if "regex" in rule and re.search(str(rule["regex"]), text):
                return spec_name
    if "default_snapshot_spec" in adapter:
        raw_default = adapter.get("default_snapshot_spec")
        if raw_default is not None:
            configured = str(raw_default).strip()
            return configured
    if signal.get("kind") == KIND_DRIFT:
        return DRIFT_SNAPSHOT_SPEC
    target = signal.get("target", {})
    if str(target.get("kind", "")).lower() == TARGET_KIND_NODE or (
        target.get("node") and not target.get("namespace")
    ):
        return NODE_SNAPSHOT_SPEC
    if target.get("namespace") and target.get("name"):
        return POD_SNAPSHOT_SPEC
    return DEFAULT_SNAPSHOT_SPEC
