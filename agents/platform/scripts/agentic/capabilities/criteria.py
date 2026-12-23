"""Criteria overlay loading, bounds enforcement, hashing, and tuning."""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from . import schema

# Structured overlay document keys.
KEY_PACK = "pack"
KEY_AUDIT = "audit"
KEY_HISTORY = "history"
KEY_UPDATED_AT = "updated_at"
KEY_PREVIOUS_REVISION = "previous_revision"
KEY_CRITERIA_REVISION = "criteria_revision"
KEY_CHANGES = "changes"
KEY_APPLIED = "applied"
KEY_BEFORE = "before"
KEY_AFTER = "after"
KEY_KEY = "key"
KEY_CHANGED = "changed"
KEY_UNCHANGED = "unchanged"
KEY_OVERLAY_PATH = "overlay_path"
KEY_REASON = "reason"

ALLOWED_ENVELOPE_KEYS = frozenset({
    schema.KEY_SCHEMA,
    KEY_PACK,
    schema.KEY_CRITERIA,
    KEY_AUDIT,
    KEY_HISTORY,
})

# Type names supported in `criteria_bounds.<key>.type`.
TYPE_BOOL = "bool"
TYPE_INT = "int"
TYPE_FLOAT = "float"
TYPE_NUMBER = "number"
TYPE_STR = "str"
TYPE_LIST = "list"
TYPE_DICT = "dict"

ASSIGNMENT_SEP = "="
YAML_SUFFIX = ".yaml"
JSON_SEPARATORS = (",", ":")
TEMP_FILE_PREFIX = ".criteria-"
TEMP_FILE_SUFFIX = ".tmp"
SOURCE_LABEL_DEFAULTS = "defaults"
SOURCE_LABEL_REPO = "repo_overlay"
SOURCE_LABEL_RUNTIME = "runtime_overlay"
SOURCE_LABEL_INLINE = "inline"
SOURCE_LABEL_EXTENSION = "repo_extension"


@dataclass(frozen=True)
class MergedCriteria:
    """Resolved effective criteria and deterministic revision for a capability pack."""

    pack_name: str
    defaults: dict[str, Any]
    merged: dict[str, Any]
    revision: str
    sources: tuple[str, ...]


def compute_criteria_revision(criteria: Mapping[str, Any]) -> str:
    """Return the first 16 hex chars of SHA-256 of canonical merged criteria JSON."""
    normalized = schema.normalize_for_json(criteria)
    canonical = json.dumps(
        normalized,
        sort_keys=True,
        separators=JSON_SEPARATORS,
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode(schema.DEFAULT_ENCODING)).hexdigest()[
        : schema.CRITERIA_REVISION_HEX_LEN
    ]


def _scan_forbidden_keys(value: Any, path_prefix: str) -> list[str]:
    hits: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_str = str(key)
            loc = f"{path_prefix}{schema.DOT_SEP}{key_str}" if path_prefix else key_str
            if key_str in schema.FORBIDDEN_CRITERIA_KEYS:
                hits.append(loc)
            hits.extend(_scan_forbidden_keys(item, loc))
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            hits.extend(_scan_forbidden_keys(item, f"{path_prefix}[{idx}]"))
    return hits


def _assert_no_forbidden_keys(mapping: Any, source_label: str) -> None:
    hits = _scan_forbidden_keys(mapping, "")
    if hits:
        raise schema.PolicyViolationError(
            f"{source_label}: forbidden red_lines override key(s): {sorted(hits)}"
        )


def repo_overlay_path(repo_dir: Path, pack_name: str) -> Path:
    """Return `<repo_dir>/.kube-agents/criteria/<pack_name>.yaml` after name checks."""
    if not schema.NAME_RE.fullmatch(pack_name):
        raise schema.SchemaValidationError(f"invalid pack name '{pack_name}'")
    return repo_dir / schema.REPO_CONFIG_DIR / schema.CRITERIA_SUBDIR / f"{pack_name}{YAML_SUFFIX}"


def load_criteria_overlay_doc(
    path: Path,
    *,
    root: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load an overlay YAML file and return `(criteria_values, raw_envelope)`.

    Supports both structured `kube-agents.criteria/v1` overlays and flat key/value
    YAML mappings. Rejects any forbidden `red_lines` override key.
    """
    raw = schema.load_yaml_mapping(path, root=root)
    _assert_no_forbidden_keys(raw, str(path))

    is_envelope = schema.KEY_SCHEMA in raw or (
        schema.KEY_CRITERIA in raw and set(raw.keys()).issubset(ALLOWED_ENVELOPE_KEYS)
    )
    if is_envelope:
        unknown = sorted(set(raw.keys()) - ALLOWED_ENVELOPE_KEYS)
        if unknown:
            raise schema.SchemaValidationError(f"{path}: unknown overlay key(s): {unknown}")
        if schema.KEY_SCHEMA in raw and raw[schema.KEY_SCHEMA] != schema.CRITERIA_OVERLAY_SCHEMA:
            raise schema.SchemaValidationError(
                f"{path}: expected schema '{schema.CRITERIA_OVERLAY_SCHEMA}', "
                f"got {raw[schema.KEY_SCHEMA]!r}"
            )
        crit = raw.get(schema.KEY_CRITERIA, {})
        if crit is None:
            crit = {}
        if not isinstance(crit, dict):
            raise schema.SchemaValidationError(f"{path}: '{schema.KEY_CRITERIA}' must be a mapping")
        if KEY_HISTORY in raw and raw[KEY_HISTORY] is not None and not isinstance(
            raw[KEY_HISTORY], list
        ):
            raise schema.SchemaValidationError(f"{path}: '{KEY_HISTORY}' must be a list")
        if KEY_AUDIT in raw and raw[KEY_AUDIT] is not None and not isinstance(
            raw[KEY_AUDIT], dict
        ):
            raise schema.SchemaValidationError(f"{path}: '{KEY_AUDIT}' must be a mapping")
        return schema.normalize_for_json(copy.deepcopy(crit)), copy.deepcopy(raw)

    return schema.normalize_for_json(copy.deepcopy(raw)), {
        schema.KEY_SCHEMA: schema.CRITERIA_OVERLAY_SCHEMA,
        schema.KEY_CRITERIA: schema.normalize_for_json(copy.deepcopy(raw)),
    }


def _matches_bound_type(value: Any, expected_type: str) -> bool:
    if expected_type == TYPE_BOOL:
        return isinstance(value, bool)
    if expected_type == TYPE_INT:
        return schema.is_strict_int(value)
    if expected_type == TYPE_FLOAT:
        return isinstance(value, float) and math.isfinite(value)
    if expected_type == TYPE_NUMBER:
        return schema.is_strict_number(value) and math.isfinite(float(value))
    if expected_type == TYPE_STR:
        return isinstance(value, str)
    if expected_type == TYPE_LIST:
        return isinstance(value, list)
    if expected_type == TYPE_DICT:
        return isinstance(value, Mapping)
    return False


def _validate_value_against_bound(
    key: str,
    value: Any,
    bound: Mapping[str, Any],
    source_label: str,
) -> None:
    if bound.get(schema.KEY_BOUND_LOCKED) is True:
        raise schema.PolicyViolationError(
            f"{source_label}: criteria key '{key}' is locked and cannot be overridden"
        )
    if schema.KEY_BOUND_TYPE in bound:
        expected_type = bound[schema.KEY_BOUND_TYPE]
        if not _matches_bound_type(value, expected_type):
            raise schema.PolicyViolationError(
                f"{source_label}: criteria key '{key}' expects type '{expected_type}', "
                f"got {type(value).__name__}"
            )
    if schema.KEY_BOUND_MIN in bound:
        min_val = bound[schema.KEY_BOUND_MIN]
        if not schema.is_strict_number(min_val):
            raise schema.PolicyViolationError(
                f"{source_label}: criteria key '{key}' has non-finite min bound {min_val!r}"
            )
        if not schema.is_strict_number(value):
            raise schema.PolicyViolationError(
                f"{source_label}: criteria key '{key}' must be a finite number >= {min_val}"
            )
        if value < min_val:
            raise schema.PolicyViolationError(
                f"{source_label}: criteria key '{key}' value {value} is below min {min_val}"
            )
    if schema.KEY_BOUND_MAX in bound:
        max_val = bound[schema.KEY_BOUND_MAX]
        if not schema.is_strict_number(max_val):
            raise schema.PolicyViolationError(
                f"{source_label}: criteria key '{key}' has non-finite max bound {max_val!r}"
            )
        if not schema.is_strict_number(value):
            raise schema.PolicyViolationError(
                f"{source_label}: criteria key '{key}' must be a finite number <= {max_val}"
            )
        if value > max_val:
            raise schema.PolicyViolationError(
                f"{source_label}: criteria key '{key}' value {value} exceeds max {max_val}"
            )
    if schema.KEY_BOUND_ENUM in bound:
        allowed = bound[schema.KEY_BOUND_ENUM]
        if not any(schema.values_equal(value, item) for item in allowed):
            raise schema.PolicyViolationError(
                f"{source_label}: criteria key '{key}' value {value!r} not in {allowed!r}"
            )
    if schema.KEY_BOUND_MIN_ITEMS in bound:
        min_items = bound[schema.KEY_BOUND_MIN_ITEMS]
        if not isinstance(value, (list, str)) or len(value) < min_items:
            raise schema.PolicyViolationError(
                f"{source_label}: criteria key '{key}' requires at least {min_items} item(s)"
            )
    if schema.KEY_BOUND_MAX_ITEMS in bound:
        max_items = bound[schema.KEY_BOUND_MAX_ITEMS]
        if not isinstance(value, (list, str)) or len(value) > max_items:
            raise schema.PolicyViolationError(
                f"{source_label}: criteria key '{key}' allows at most {max_items} item(s)"
            )
    if schema.KEY_BOUND_PATTERN in bound:
        pattern = bound[schema.KEY_BOUND_PATTERN]
        if not isinstance(value, str) or re.search(pattern, value) is None:
            raise schema.PolicyViolationError(
                f"{source_label}: criteria key '{key}' does not match pattern '{pattern}'"
            )


def _flatten_dot_paths(mapping: Mapping[str, Any], prefix: str = "") -> list[tuple[str, Any]]:
    items: list[tuple[str, Any]] = []
    for key, value in mapping.items():
        path = f"{prefix}{schema.DOT_SEP}{key}" if prefix else str(key)
        items.append((path, value))
        if isinstance(value, Mapping):
            items.extend(_flatten_dot_paths(value, path))
    return items


def _dot_path_exists(mapping: Mapping[str, Any], path: str) -> bool:
    if path in mapping:
        return True
    current: Any = mapping
    for part in path.split(schema.DOT_SEP):
        if not isinstance(current, Mapping) or part not in current:
            return False
        current = current[part]
    return True


def _set_nested_value(target: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(schema.DOT_SEP)
    current = target
    for part in parts[:-1]:
        existing = current.get(part)
        if not isinstance(existing, dict):
            existing = {}
            current[part] = existing
        current = existing
    current[parts[-1]] = copy.deepcopy(value)


def _get_nested_value(target: Mapping[str, Any], path: str) -> tuple[bool, Any]:
    if path in target:
        return True, target[path]
    current: Any = target
    for part in path.split(schema.DOT_SEP):
        if not isinstance(current, Mapping) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _locked_descendants(
    prefix: str,
    bounds: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    needle = f"{prefix}{schema.DOT_SEP}"
    return [
        bound_key
        for bound_key, bound_spec in bounds.items()
        if bound_key.startswith(needle) and bound_spec.get(schema.KEY_BOUND_LOCKED) is True
    ]


def _locked_ancestors(
    path: str,
    bounds: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    parts = path.split(schema.DOT_SEP)
    hits: list[str] = []
    for idx in range(1, len(parts)):
        anc = schema.DOT_SEP.join(parts[:idx])
        spec = bounds.get(anc)
        if spec is not None and spec.get(schema.KEY_BOUND_LOCKED) is True:
            hits.append(anc)
    return hits


def _validate_and_merge_value(
    path: str,
    existing: Any,
    has_existing: bool,
    value: Any,
    *,
    defaults: Mapping[str, Any],
    bounds: Mapping[str, Mapping[str, Any]],
    strict: bool,
    source_label: str,
    errors: list[str],
) -> tuple[bool, Any]:
    """Recursively validate and deep-merge `value` at `path` into `existing`."""
    if strict and not _dot_path_exists(defaults, path) and path not in bounds:
        errors.append(
            f"{source_label}: unknown criteria key '{path}' (strict mode enabled)"
        )
        return False, existing

    for anc in _locked_ancestors(path, bounds):
        errors.append(
            f"{source_label}: criteria key '{path}' cannot override locked ancestor '{anc}'"
        )
        return False, existing

    if path in bounds:
        try:
            _validate_value_against_bound(path, value, bounds[path], source_label)
        except schema.PolicyViolationError as exc:
            errors.append(str(exc))
            return False, existing

    if isinstance(value, Mapping):
        merged_sub = copy.deepcopy(existing) if (has_existing and isinstance(existing, dict)) else {}
        for raw_sub_k, raw_sub_v in value.items():
            sub_k = str(raw_sub_k)
            if not sub_k or sub_k in schema.FORBIDDEN_CRITERIA_KEYS:
                errors.append(f"{source_label}: invalid or forbidden key '{path}{schema.DOT_SEP}{sub_k}'")
                continue
            sub_path = f"{path}{schema.DOT_SEP}{sub_k}"
            ok, updated_child = _validate_and_merge_value(
                sub_path,
                merged_sub.get(sub_k),
                sub_k in merged_sub,
                raw_sub_v,
                defaults=defaults,
                bounds=bounds,
                strict=strict,
                source_label=source_label,
                errors=errors,
            )
            if ok:
                merged_sub[sub_k] = updated_child
        if path in bounds and has_existing and isinstance(existing, dict):
            try:
                _validate_value_against_bound(path, merged_sub, bounds[path], source_label)
            except schema.PolicyViolationError as exc:
                errors.append(str(exc))
                return False, existing
        return True, merged_sub

    locked_children = _locked_descendants(path, bounds)
    if locked_children:
        for bound_key in locked_children:
            errors.append(
                f"{source_label}: cannot replace '{path}' because nested key "
                f"'{bound_key}' is locked"
            )
        return False, existing
    return True, copy.deepcopy(value)


def apply_overlay_to_criteria(
    base: dict[str, Any],
    overlay: Mapping[str, Any],
    *,
    defaults: Mapping[str, Any],
    bounds: Mapping[str, Mapping[str, Any]],
    strict: bool,
    source_label: str,
) -> dict[str, Any]:
    """Validate and apply one criteria overlay mapping onto `base`."""
    _assert_no_forbidden_keys(overlay, source_label)
    result = copy.deepcopy(base)
    errors: list[str] = []

    for raw_key, raw_value in overlay.items():
        key = str(raw_key)
        value = schema.normalize_for_json(copy.deepcopy(raw_value))
        use_dot_path = (
            schema.DOT_SEP in key and key not in defaults and key not in bounds
        )
        if key in schema.FORBIDDEN_CRITERIA_KEYS:
            errors.append(f"{source_label}: forbidden key '{key}'")
            continue
        if use_dot_path:
            segments = key.split(schema.DOT_SEP)
            if any(not seg or seg in schema.FORBIDDEN_CRITERIA_KEYS for seg in segments):
                errors.append(f"{source_label}: invalid or forbidden key '{key}'")
                continue
            has_existing, existing_val = _get_nested_value(result, key)
        else:
            has_existing = key in result
            existing_val = result.get(key)

        ok, merged_val = _validate_and_merge_value(
            key,
            existing_val,
            has_existing,
            value,
            defaults=defaults,
            bounds=bounds,
            strict=strict,
            source_label=source_label,
            errors=errors,
        )
        if not ok:
            continue
        if use_dot_path:
            _set_nested_value(result, key, merged_val)
        else:
            result[key] = merged_val

    if errors:
        raise schema.PolicyViolationError("; ".join(errors), errors=errors)
    return result


def merge_criteria(
    pack_data: Mapping[str, Any],
    *,
    repo_dir: Path | None = None,
    runtime_overlay_dir: Path | None = None,
    inline_overrides: Mapping[str, Any] | None = None,
) -> MergedCriteria:
    """Resolve effective criteria from pack defaults plus repo/runtime/inline overlays."""
    pack_name = str(pack_data[schema.KEY_NAME])
    defaults = schema.normalize_for_json(copy.deepcopy(pack_data.get(schema.KEY_CRITERIA, {})))
    bounds = pack_data.get(schema.KEY_CRITERIA_BOUNDS, {})
    strict = bool(pack_data.get(schema.KEY_STRICT, False))

    merged = copy.deepcopy(defaults)
    sources: list[str] = [SOURCE_LABEL_DEFAULTS]

    if repo_dir is not None:
        rel_overlay = f"{schema.REPO_CONFIG_DIR}/{schema.CRITERIA_SUBDIR}/{pack_name}{YAML_SUFFIX}"
        candidate = repo_overlay_path(repo_dir, pack_name)
        linked = schema.find_symlink_component(repo_dir, rel_overlay)
        if linked is not None:
            raise schema.SchemaValidationError(
                f"{candidate}: '{linked}' is a symbolic link and cannot be followed"
            )
        if candidate.is_file():
            overlay_vals, _ = load_criteria_overlay_doc(candidate, root=repo_dir)
            merged = apply_overlay_to_criteria(
                merged,
                overlay_vals,
                defaults=defaults,
                bounds=bounds,
                strict=strict,
                source_label=f"{SOURCE_LABEL_REPO}:{rel_overlay}",
            )
            sources.append(f"{SOURCE_LABEL_REPO}:{rel_overlay}")

    if runtime_overlay_dir is not None:
        runtime_rel = f"{pack_name}{YAML_SUFFIX}"
        runtime_candidate = runtime_overlay_dir / runtime_rel
        linked = schema.find_symlink_component(runtime_overlay_dir, runtime_rel)
        if linked is not None:
            raise schema.SchemaValidationError(
                f"{runtime_candidate}: '{linked}' is a symbolic link and cannot be followed"
            )
        if runtime_candidate.is_file():
            overlay_vals, _ = load_criteria_overlay_doc(
                runtime_candidate, root=runtime_overlay_dir
            )
            merged = apply_overlay_to_criteria(
                merged,
                overlay_vals,
                defaults=defaults,
                bounds=bounds,
                strict=strict,
                source_label=f"{SOURCE_LABEL_RUNTIME}:{runtime_rel}",
            )
            sources.append(f"{SOURCE_LABEL_RUNTIME}:{runtime_rel}")

    if inline_overrides:
        merged = apply_overlay_to_criteria(
            merged,
            inline_overrides,
            defaults=defaults,
            bounds=bounds,
            strict=strict,
            source_label=SOURCE_LABEL_INLINE,
        )
        sources.append(SOURCE_LABEL_INLINE)

    return MergedCriteria(
        pack_name=pack_name,
        defaults=defaults,
        merged=merged,
        revision=compute_criteria_revision(merged),
        sources=tuple(sources),
    )


def parse_set_assignment(raw: str) -> tuple[str, Any]:
    """Parse a `key=val` CLI assignment safely using `yaml.safe_load`."""
    if ASSIGNMENT_SEP not in raw:
        raise schema.SchemaValidationError(
            f"invalid --set assignment {raw!r}: expected 'key=value'"
        )
    key_part, val_part = raw.split(ASSIGNMENT_SEP, 1)
    key = key_part.strip()
    if not key:
        raise schema.SchemaValidationError(
            f"invalid --set assignment {raw!r}: key must not be empty"
        )
    if val_part == "":
        return key, ""
    parsed = schema.safe_yaml_load(val_part, f"--set {key}")
    return key, schema.normalize_for_json(parsed)


def _write_yaml_atomic(target: Path, document: Mapping[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    rendered = yaml.safe_dump(
        schema.normalize_for_json(document),
        sort_keys=True,
        default_flow_style=False,
        allow_unicode=False,
    )
    fd, tmp_name = tempfile.mkstemp(
        prefix=TEMP_FILE_PREFIX,
        suffix=TEMP_FILE_SUFFIX,
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=schema.DEFAULT_ENCODING) as handle:
            handle.write(rendered)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def tune_criteria(
    pack_data: Mapping[str, Any],
    assignments: list[str],
    *,
    reason: str = "",
    repo_dir: Path | None = None,
    runtime_overlay_dir: Path | None = None,
    apply: bool = False,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Preview or apply validated `--set key=val` changes to a pack's criteria."""
    if not assignments:
        raise schema.SchemaValidationError("at least one --set key=value assignment is required")
    if apply and repo_dir is None:
        raise schema.SchemaValidationError("--apply requires --repo-dir")

    pack_name = str(pack_data[schema.KEY_NAME])
    parsed_updates: dict[str, Any] = {}
    for raw in assignments:
        key, value = parse_set_assignment(raw)
        parsed_updates[key] = value

    _assert_no_forbidden_keys(parsed_updates, SOURCE_LABEL_INLINE)

    before = merge_criteria(
        pack_data,
        repo_dir=repo_dir,
        runtime_overlay_dir=runtime_overlay_dir,
    )

    existing_overlay: dict[str, Any] = {}
    existing_doc: dict[str, Any] = {
        schema.KEY_SCHEMA: schema.CRITERIA_OVERLAY_SCHEMA,
        KEY_PACK: pack_name,
        schema.KEY_CRITERIA: {},
    }
    target_path: Path | None = None
    if repo_dir is not None:
        rel_overlay = f"{schema.REPO_CONFIG_DIR}/{schema.CRITERIA_SUBDIR}/{pack_name}{YAML_SUFFIX}"
        linked = schema.find_symlink_component(repo_dir, rel_overlay)
        if linked is not None:
            raise schema.SchemaValidationError(
                f"{repo_dir / rel_overlay}: '{linked}' is a symbolic link and cannot be followed"
            )
        target_path = repo_overlay_path(repo_dir, pack_name)
        if target_path.is_file():
            existing_overlay, existing_doc = load_criteria_overlay_doc(target_path, root=repo_dir)

    after = merge_criteria(
        pack_data,
        repo_dir=repo_dir,
        runtime_overlay_dir=runtime_overlay_dir,
        inline_overrides=parsed_updates,
    )

    changes: list[dict[str, Any]] = []
    unchanged: list[str] = []
    for key in parsed_updates:
        _, old_val = _get_nested_value(before.merged, key)
        _, new_val = _get_nested_value(after.merged, key)
        if schema.values_equal(old_val, new_val):
            unchanged.append(key)
        else:
            changes.append({KEY_KEY: key, KEY_BEFORE: old_val, KEY_AFTER: new_val})

    updated_at = schema.utc_now_iso(now)
    changed = before.revision != after.revision
    audit_note: dict[str, Any] = {
        KEY_REASON: reason.strip(),
        KEY_UPDATED_AT: updated_at,
        KEY_PREVIOUS_REVISION: before.revision,
        KEY_CRITERIA_REVISION: after.revision,
        KEY_CHANGES: changes,
    }

    if apply and target_path is not None:
        defaults = pack_data.get(schema.KEY_CRITERIA, {})
        bounds = pack_data.get(schema.KEY_CRITERIA_BOUNDS, {})
        next_overlay = copy.deepcopy(existing_overlay)
        for key, value in parsed_updates.items():
            if schema.DOT_SEP in key and key not in defaults and key not in bounds:
                _set_nested_value(next_overlay, key, value)
            else:
                next_overlay[key] = copy.deepcopy(value)
        history = list(existing_doc.get(KEY_HISTORY, []))
        history.append(audit_note)
        out_doc: dict[str, Any] = {
            schema.KEY_SCHEMA: schema.CRITERIA_OVERLAY_SCHEMA,
            KEY_PACK: pack_name,
            schema.KEY_CRITERIA: next_overlay,
            KEY_AUDIT: audit_note,
            KEY_HISTORY: history,
        }
        _write_yaml_atomic(target_path, out_doc)

    return {
        KEY_PACK: pack_name,
        KEY_APPLIED: apply,
        KEY_OVERLAY_PATH: str(target_path) if target_path is not None else "",
        KEY_PREVIOUS_REVISION: before.revision,
        KEY_CRITERIA_REVISION: after.revision,
        KEY_CHANGED: changed,
        KEY_BEFORE: before.merged,
        KEY_AFTER: after.merged,
        KEY_CHANGES: changes,
        KEY_UNCHANGED: unchanged,
        KEY_AUDIT: audit_note,
    }
