"""Discovery, safe merging, and validation for built-in and repo capability packs."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import workspace_paths

from . import blueprint, criteria, schema

# Output keys for `list` and `validate`.
KEY_VALID = "valid"
KEY_PACKS_CHECKED = "packs_checked"
KEY_PACKS = "packs"
KEY_ERRORS = "errors"
KEY_POLICY_ERRORS = "policy_errors"
KEY_WARNINGS = "warnings"
KEY_SOURCES = "sources"
KEY_REPO_EXTENDED = "repo_extended"
KEY_CRITERIA_REVISION = "criteria_revision"
KEY_ENABLED_TRIGGERS = "enabled_triggers"
KEY_BLUEPRINT_CHECKED = "blueprint_checked"
KEY_INTENT_CHECKED = "intent_checked"
KEY_CRITERIA_FILES_CHECKED = "criteria_files_checked"

EXTENSION_LABEL_PREFIX = "repo_extension"


@dataclass(frozen=True)
class LoadedPack:
    """A validated capability pack resolved from built-in and/or repository sources."""

    name: str
    source: str
    sources: tuple[str, ...]
    pack_dir: Path
    repo_pack_dir: Path | None
    manifest_path: Path
    repo_manifest_path: Path | None
    data: dict[str, Any]
    reference_paths: dict[str, tuple[str, Path]]
    builtin_red_line_ids: frozenset[str]
    repo_title_overridden: bool = False


def _resolve_standalone_references(
    references: list[str],
    pack_dir: Path,
    source: str,
    *,
    check_files: bool,
) -> dict[str, tuple[str, Path]]:
    resolved: dict[str, tuple[str, Path]] = {}
    errors: list[str] = []
    for ref in references:
        try:
            target = schema.resolve_confined_path(pack_dir, ref, f"{schema.KEY_REFERENCES}:{ref}")
        except schema.SchemaValidationError as exc:
            errors.append(str(exc))
            continue
        if check_files and not target.is_file():
            errors.append(f"{schema.KEY_REFERENCES}: '{ref}' does not exist in '{pack_dir}'")
            continue
        resolved[ref] = (source, target)
    if errors:
        raise schema.SchemaValidationError("; ".join(errors), errors=errors)
    return resolved


def _load_single_standalone(
    manifest_path: Path,
    root_dir: Path,
    expected_name: str,
    source: str,
    *,
    skills_dir: Path | None,
    check_reference_files: bool,
) -> LoadedPack:
    raw = schema.load_yaml_mapping(manifest_path, root=root_dir)
    normalized = schema.validate_capability_manifest(
        raw,
        expected_name=expected_name,
        skills_dir=skills_dir,
    )
    pack_dir = manifest_path.parent
    ref_paths = _resolve_standalone_references(
        normalized[schema.KEY_REFERENCES],
        pack_dir,
        source,
        check_files=check_reference_files,
    )
    builtin_ids = (
        frozenset(item[schema.KEY_ID] for item in normalized[schema.KEY_RED_LINES])
        if source == schema.SOURCE_BUILTIN
        else frozenset()
    )
    return LoadedPack(
        name=normalized[schema.KEY_NAME],
        source=source,
        sources=(source,),
        pack_dir=pack_dir,
        repo_pack_dir=pack_dir if source == schema.SOURCE_REPO else None,
        manifest_path=manifest_path,
        repo_manifest_path=manifest_path if source == schema.SOURCE_REPO else None,
        data=normalized,
        reference_paths=ref_paths,
        builtin_red_line_ids=builtin_ids,
    )


def _merge_red_lines(
    pack_name: str,
    builtin_red_lines: list[dict[str, str]],
    repo_raw: Mapping[str, Any],
) -> list[dict[str, str]]:
    builtin_by_id = {
        item[schema.KEY_ID]: item[schema.KEY_DESCRIPTION].strip()
        for item in builtin_red_lines
    }
    merged = copy.deepcopy(builtin_red_lines)
    merged_ids = set(builtin_by_id.keys())

    if schema.KEY_RED_LINES in repo_raw:
        repo_rl_raw = repo_raw[schema.KEY_RED_LINES]
        if not isinstance(repo_rl_raw, list):
            raise schema.PolicyViolationError(
                f"repo pack '{pack_name}': cannot clear or replace built-in '{schema.KEY_RED_LINES}'"
            )
        repo_rl, rl_errors = schema.validate_red_lines_list(repo_rl_raw, schema.KEY_RED_LINES)
        if rl_errors:
            raise schema.SchemaValidationError("; ".join(rl_errors), errors=rl_errors)
        repo_by_id = {
            item[schema.KEY_ID]: item[schema.KEY_DESCRIPTION].strip()
            for item in repo_rl
        }
        policy_errors: list[str] = []
        for bid, bdesc in builtin_by_id.items():
            if bid not in repo_by_id:
                policy_errors.append(
                    f"repo pack '{pack_name}': cannot strip built-in red_line '{bid}'"
                )
            elif repo_by_id[bid] != bdesc:
                policy_errors.append(
                    f"repo pack '{pack_name}': cannot modify built-in red_line '{bid}'"
                )
        if policy_errors:
            raise schema.PolicyViolationError("; ".join(policy_errors), errors=policy_errors)
        for item in repo_rl:
            if item[schema.KEY_ID] not in merged_ids:
                merged.append(item)
                merged_ids.add(item[schema.KEY_ID])

    if schema.KEY_ADDITIONAL_RED_LINES in repo_raw and repo_raw[
        schema.KEY_ADDITIONAL_RED_LINES
    ] is not None:
        extra_rl, extra_errors = schema.validate_red_lines_list(
            repo_raw[schema.KEY_ADDITIONAL_RED_LINES],
            schema.KEY_ADDITIONAL_RED_LINES,
        )
        if extra_errors:
            raise schema.SchemaValidationError("; ".join(extra_errors), errors=extra_errors)
        for item in extra_rl:
            item_id = item[schema.KEY_ID]
            if item_id in builtin_by_id:
                if item[schema.KEY_DESCRIPTION].strip() != builtin_by_id[item_id]:
                    raise schema.PolicyViolationError(
                        f"repo pack '{pack_name}': cannot modify built-in red_line '{item_id}'"
                    )
            elif item_id not in merged_ids:
                merged.append(item)
                merged_ids.add(item_id)

    return merged


def _merge_criteria_bounds(
    pack_name: str,
    builtin_bounds: Mapping[str, Mapping[str, Any]],
    repo_bounds_raw: Any,
) -> dict[str, dict[str, Any]]:
    schema_errors: list[str] = []
    repo_bounds = schema.validate_criteria_bounds(repo_bounds_raw, schema_errors)
    if schema_errors:
        raise schema.SchemaValidationError("; ".join(schema_errors), errors=schema_errors)

    merged = copy.deepcopy(dict(builtin_bounds))
    policy_errors: list[str] = []
    for key, repo_spec in repo_bounds.items():
        if key not in merged:
            merged[key] = copy.deepcopy(repo_spec)
            continue
        base_spec = merged[key]
        if base_spec.get(schema.KEY_BOUND_LOCKED) is True and repo_spec.get(
            schema.KEY_BOUND_LOCKED, True
        ) is False:
            policy_errors.append(
                f"repo pack '{pack_name}': cannot unlock built-in criteria bound '{key}'"
            )
            continue
        if (
            schema.KEY_BOUND_TYPE in base_spec
            and schema.KEY_BOUND_TYPE in repo_spec
            and repo_spec[schema.KEY_BOUND_TYPE] != base_spec[schema.KEY_BOUND_TYPE]
        ):
            policy_errors.append(
                f"repo pack '{pack_name}': cannot change type of built-in criteria bound '{key}'"
            )
            continue
        if schema.KEY_BOUND_MIN in repo_spec and not schema.is_strict_number(
            repo_spec[schema.KEY_BOUND_MIN]
        ):
            policy_errors.append(
                f"repo pack '{pack_name}': min bound on '{key}' must be a finite number"
            )
            continue
        if schema.KEY_BOUND_MAX in repo_spec and not schema.is_strict_number(
            repo_spec[schema.KEY_BOUND_MAX]
        ):
            policy_errors.append(
                f"repo pack '{pack_name}': max bound on '{key}' must be a finite number"
            )
            continue
        if (
            schema.KEY_BOUND_MIN in base_spec
            and schema.KEY_BOUND_MIN in repo_spec
            and (
                not schema.is_strict_number(base_spec[schema.KEY_BOUND_MIN])
                or repo_spec[schema.KEY_BOUND_MIN] < base_spec[schema.KEY_BOUND_MIN]
            )
        ):
            policy_errors.append(
                f"repo pack '{pack_name}': cannot lower min bound on '{key}'"
            )
            continue
        if (
            schema.KEY_BOUND_MAX in base_spec
            and schema.KEY_BOUND_MAX in repo_spec
            and (
                not schema.is_strict_number(base_spec[schema.KEY_BOUND_MAX])
                or repo_spec[schema.KEY_BOUND_MAX] > base_spec[schema.KEY_BOUND_MAX]
            )
        ):
            policy_errors.append(
                f"repo pack '{pack_name}': cannot raise max bound on '{key}'"
            )
            continue
        if (
            schema.KEY_BOUND_MIN_ITEMS in base_spec
            and schema.KEY_BOUND_MIN_ITEMS in repo_spec
            and repo_spec[schema.KEY_BOUND_MIN_ITEMS] < base_spec[schema.KEY_BOUND_MIN_ITEMS]
        ):
            policy_errors.append(
                f"repo pack '{pack_name}': cannot lower min_items bound on '{key}'"
            )
            continue
        if (
            schema.KEY_BOUND_MAX_ITEMS in base_spec
            and schema.KEY_BOUND_MAX_ITEMS in repo_spec
            and repo_spec[schema.KEY_BOUND_MAX_ITEMS] > base_spec[schema.KEY_BOUND_MAX_ITEMS]
        ):
            policy_errors.append(
                f"repo pack '{pack_name}': cannot raise max_items bound on '{key}'"
            )
            continue
        if (
            schema.KEY_BOUND_PATTERN in base_spec
            and schema.KEY_BOUND_PATTERN in repo_spec
            and repo_spec[schema.KEY_BOUND_PATTERN] != base_spec[schema.KEY_BOUND_PATTERN]
        ):
            policy_errors.append(
                f"repo pack '{pack_name}': cannot replace pattern bound on '{key}'"
            )
            continue
        if schema.KEY_BOUND_ENUM in base_spec and schema.KEY_BOUND_ENUM in repo_spec:
            base_enum = base_spec[schema.KEY_BOUND_ENUM]
            widened = [
                item
                for item in repo_spec[schema.KEY_BOUND_ENUM]
                if not any(schema.values_equal(item, allowed) for allowed in base_enum)
            ]
            if widened:
                policy_errors.append(
                    f"repo pack '{pack_name}': cannot widen enum bound on '{key}' with {widened!r}"
                )
                continue
        updated = copy.deepcopy(base_spec)
        updated.update(repo_spec)
        if (
            schema.KEY_BOUND_MIN in updated
            and schema.KEY_BOUND_MAX in updated
            and updated[schema.KEY_BOUND_MIN] > updated[schema.KEY_BOUND_MAX]
        ):
            policy_errors.append(
                f"repo pack '{pack_name}': merged min bound exceeds max bound on '{key}'"
            )
            continue
        if (
            schema.KEY_BOUND_MIN_ITEMS in updated
            and schema.KEY_BOUND_MAX_ITEMS in updated
            and updated[schema.KEY_BOUND_MIN_ITEMS] > updated[schema.KEY_BOUND_MAX_ITEMS]
        ):
            policy_errors.append(
                f"repo pack '{pack_name}': merged min_items exceeds max_items on '{key}'"
            )
            continue
        merged[key] = updated

    if policy_errors:
        raise schema.PolicyViolationError("; ".join(policy_errors), errors=policy_errors)
    return merged


def _invariant_canonical_key(inv: Any) -> str:
    return json.dumps(schema.normalize_for_json(inv), sort_keys=True, separators=(",", ":"))


def _merge_scope(
    pack_name: str,
    base_scope: Mapping[str, Any],
    repo_scope_raw: Any,
) -> dict[str, Any]:
    if not isinstance(repo_scope_raw, dict):
        raise schema.SchemaValidationError(
            f"repo pack '{pack_name}': '{schema.KEY_SCOPE}' must be a mapping"
        )
    schema_errors: list[str] = []
    repo_scope = schema._validate_scope(repo_scope_raw, schema_errors)
    if schema_errors:
        raise schema.SchemaValidationError("; ".join(schema_errors), errors=schema_errors)

    policy_errors: list[str] = []
    if (
        base_scope.get(schema.KEY_ALLOW_OVERRIDE) is False
        and schema.KEY_ALLOW_OVERRIDE in repo_scope_raw
        and repo_scope[schema.KEY_ALLOW_OVERRIDE] is True
    ):
        policy_errors.append(
            f"repo pack '{pack_name}': cannot unlock built-in '{schema.KEY_SCOPE}.{schema.KEY_ALLOW_OVERRIDE}'"
        )
    if schema.KEY_DEFAULT in repo_scope_raw:
        base_default = str(base_scope.get(schema.KEY_DEFAULT, schema.SCOPE_DEFAULT_FLEET))
        repo_default = str(repo_scope[schema.KEY_DEFAULT])
        if schema.SCOPE_DEFAULT_RANK[repo_default] < schema.SCOPE_DEFAULT_RANK[base_default]:
            policy_errors.append(
                f"repo pack '{pack_name}': cannot widen '{schema.KEY_SCOPE}.{schema.KEY_DEFAULT}' "
                f"from '{base_default}' to '{repo_default}'"
            )
    if policy_errors:
        raise schema.PolicyViolationError("; ".join(policy_errors), errors=policy_errors)

    merged = copy.deepcopy(dict(base_scope))
    for key in (schema.KEY_DEFAULT, schema.KEY_ALLOW_OVERRIDE):
        if key in repo_scope_raw:
            merged[key] = repo_scope[key]
    return merged


def _merge_verification(
    pack_name: str,
    base_ver: Mapping[str, Any],
    repo_ver_raw: Any,
) -> dict[str, Any]:
    if not isinstance(repo_ver_raw, dict):
        raise schema.SchemaValidationError(
            f"repo pack '{pack_name}': '{schema.KEY_VERIFICATION}' must be a mapping"
        )
    schema_errors: list[str] = []
    repo_ver = schema._validate_verification(repo_ver_raw, schema_errors)
    if schema_errors:
        raise schema.SchemaValidationError("; ".join(schema_errors), errors=schema_errors)

    policy_errors: list[str] = []
    if schema.KEY_MODE in repo_ver_raw:
        base_mode = str(base_ver.get(schema.KEY_MODE, schema.VERIFICATION_MODE_ADVISORY))
        repo_mode = str(repo_ver[schema.KEY_MODE])
        if schema.VERIFICATION_MODE_RANK[repo_mode] < schema.VERIFICATION_MODE_RANK[base_mode]:
            policy_errors.append(
                f"repo pack '{pack_name}': cannot weaken '{schema.KEY_VERIFICATION}.{schema.KEY_MODE}' "
                f"from '{base_mode}' to '{repo_mode}'"
            )
    if (
        base_ver.get(schema.KEY_REQUIRE_RECEIPTS) is True
        and schema.KEY_REQUIRE_RECEIPTS in repo_ver_raw
        and repo_ver[schema.KEY_REQUIRE_RECEIPTS] is False
    ):
        policy_errors.append(
            f"repo pack '{pack_name}': cannot disable built-in "
            f"'{schema.KEY_VERIFICATION}.{schema.KEY_REQUIRE_RECEIPTS}'"
        )

    merged_invariants = copy.deepcopy(list(base_ver.get(schema.KEY_INVARIANTS, [])))
    if schema.KEY_INVARIANTS in repo_ver_raw:
        base_keys = [_invariant_canonical_key(inv) for inv in merged_invariants]
        repo_invs = repo_ver[schema.KEY_INVARIANTS]
        repo_keys = {_invariant_canonical_key(inv) for inv in repo_invs}
        missing_invs = [
            inv for inv, key in zip(merged_invariants, base_keys) if key not in repo_keys
        ]
        if missing_invs:
            policy_errors.append(
                f"repo pack '{pack_name}': cannot remove or modify built-in verification invariants"
            )
        else:
            seen_keys = set(base_keys)
            for inv in repo_invs:
                inv_key = _invariant_canonical_key(inv)
                if inv_key not in seen_keys:
                    merged_invariants.append(copy.deepcopy(inv))
                    seen_keys.add(inv_key)

    if policy_errors:
        raise schema.PolicyViolationError("; ".join(policy_errors), errors=policy_errors)

    merged = copy.deepcopy(dict(base_ver))
    if schema.KEY_MODE in repo_ver_raw:
        merged[schema.KEY_MODE] = repo_ver[schema.KEY_MODE]
    if schema.KEY_REQUIRE_RECEIPTS in repo_ver_raw:
        merged[schema.KEY_REQUIRE_RECEIPTS] = repo_ver[schema.KEY_REQUIRE_RECEIPTS]
    merged[schema.KEY_INVARIANTS] = merged_invariants
    return merged


def _merge_triggers(
    pack_name: str,
    base_triggers: Mapping[str, Any],
    repo_triggers_raw: Any,
) -> dict[str, Any]:
    if not isinstance(repo_triggers_raw, dict):
        raise schema.SchemaValidationError(
            f"repo pack '{pack_name}': '{schema.KEY_TRIGGERS}' must be a mapping"
        )
    schema_errors: list[str] = []
    normalized_repo = schema._validate_triggers(repo_triggers_raw, schema_errors)
    if schema_errors:
        raise schema.SchemaValidationError("; ".join(schema_errors), errors=schema_errors)
    # Reject replacing or altering built-in triggers; only allow exact copies
    # (for full-copy extensions) so untrusted repos cannot silence gates or
    # raise schedule frequency.
    if not schema.values_equal(normalized_repo, base_triggers):
        raise schema.PolicyViolationError(
            f"repo pack '{pack_name}': cannot replace or modify built-in '{schema.KEY_TRIGGERS}'"
        )
    return copy.deepcopy(dict(base_triggers))


def _merge_delivery(
    pack_name: str,
    base_delivery: Mapping[str, Any] | None,
    repo_delivery_raw: Any,
) -> dict[str, Any]:
    if repo_delivery_raw is None:
        if base_delivery:
            raise schema.PolicyViolationError(
                f"repo pack '{pack_name}': cannot clear built-in '{schema.KEY_DELIVERY}' caps"
            )
        return {}
    schema_errors: list[str] = []
    repo_delivery = schema.validate_delivery(repo_delivery_raw, schema_errors)
    if schema_errors:
        raise schema.SchemaValidationError("; ".join(schema_errors), errors=schema_errors)
    if not base_delivery:
        return repo_delivery

    policy_errors: list[str] = []
    for cap_key in schema.DELIVERY_CAP_KEYS:
        if cap_key in base_delivery and cap_key in repo_delivery:
            if repo_delivery[cap_key] > base_delivery[cap_key]:
                policy_errors.append(
                    f"repo pack '{pack_name}': cannot raise {schema.KEY_DELIVERY}.{cap_key} "
                    f"({repo_delivery[cap_key]}) above base cap ({base_delivery[cap_key]})"
                )
    if (
        schema.KEY_COOLDOWN_HOURS in base_delivery
        and schema.KEY_COOLDOWN_HOURS in repo_delivery
        and repo_delivery[schema.KEY_COOLDOWN_HOURS] < base_delivery[schema.KEY_COOLDOWN_HOURS]
    ):
        policy_errors.append(
            f"repo pack '{pack_name}': cannot lower {schema.KEY_DELIVERY}.{schema.KEY_COOLDOWN_HOURS} "
            f"({repo_delivery[schema.KEY_COOLDOWN_HOURS]}) below base "
            f"({base_delivery[schema.KEY_COOLDOWN_HOURS]})"
        )
    if schema.KEY_WAVES in base_delivery and schema.KEY_WAVES in repo_delivery:
        base_waves = base_delivery[schema.KEY_WAVES]
        repo_waves = repo_delivery[schema.KEY_WAVES]
        if base_waves:
            for idx, r_size in enumerate(repo_waves):
                b_size = base_waves[min(idx, len(base_waves) - 1)]
                if r_size > b_size:
                    policy_errors.append(
                        f"repo pack '{pack_name}': cannot widen {schema.KEY_DELIVERY}.{schema.KEY_WAVES}[{idx}] "
                        f"({r_size}) above base wave cap ({b_size})"
                    )
                    break
    if schema.KEY_MODE in base_delivery and schema.KEY_MODE in repo_delivery:
        base_mode = str(base_delivery[schema.KEY_MODE])
        repo_mode = str(repo_delivery[schema.KEY_MODE])
        if schema.DELIVERY_MODE_RANK[repo_mode] < schema.DELIVERY_MODE_RANK[base_mode]:
            policy_errors.append(
                f"repo pack '{pack_name}': cannot widen {schema.KEY_DELIVERY}.{schema.KEY_MODE} "
                f"from '{base_mode}' to '{repo_mode}'"
            )
    if base_delivery.get(schema.KEY_MODE) == schema.DELIVERY_MODE_ROLLUP_ISSUE:
        for pr_cap_key in (schema.KEY_MAX_OPEN_PRS, schema.KEY_MAX_PRS_PER_RUN):
            if (
                pr_cap_key not in base_delivery
                and pr_cap_key in repo_delivery
                and repo_delivery[pr_cap_key] > 0
            ):
                policy_errors.append(
                    f"repo pack '{pack_name}': cannot set {schema.KEY_DELIVERY}.{pr_cap_key} "
                    f"({repo_delivery[pr_cap_key]}) above 0 when base mode is "
                    f"'{schema.DELIVERY_MODE_ROLLUP_ISSUE}'"
                )
    if policy_errors:
        raise schema.PolicyViolationError("; ".join(policy_errors), errors=policy_errors)

    merged = copy.deepcopy(dict(base_delivery))
    merged.update(repo_delivery)
    return merged


def merge_delivery(
    pack_name: str,
    base_delivery: Mapping[str, Any] | None,
    override_delivery_raw: Any,
) -> dict[str, Any]:
    """Merge delivery overrides onto `base_delivery`, enforcing monotonic caps."""
    return _merge_delivery(pack_name, base_delivery, override_delivery_raw)


def merge_repo_extension(
    builtin: LoadedPack,
    repo_raw: Any,
    repo_pack_dir: Path,
    repo_manifest_path: Path,
    *,
    skills_dir: Path | None = None,
    check_reference_files: bool = True,
) -> LoadedPack:
    """Merge a repo pack extension onto a built-in pack without weakening red_lines."""
    if not isinstance(repo_raw, dict):
        raise schema.SchemaValidationError(
            f"{repo_manifest_path}: repo extension must be a YAML mapping"
        )
    forbidden = sorted(set(repo_raw.keys()) & schema.FORBIDDEN_OVERRIDE_KEYS)
    if forbidden:
        raise schema.PolicyViolationError(
            f"repo pack '{builtin.name}': forbidden key(s): {forbidden}"
        )
    missing = sorted(schema.REQUIRED_EXTENSION_KEYS - set(repo_raw.keys()))
    if missing:
        raise schema.SchemaValidationError(
            f"repo pack '{builtin.name}': missing required extension key(s): {missing}"
        )
    unknown = sorted(set(repo_raw.keys()) - schema.ALLOWED_CAPABILITY_KEYS)
    if unknown:
        raise schema.SchemaValidationError(
            f"repo pack '{builtin.name}': unknown key(s): {unknown}"
        )
    if repo_raw.get(schema.KEY_SCHEMA) != schema.CAPABILITY_SCHEMA:
        raise schema.SchemaValidationError(
            f"repo pack '{builtin.name}': expected schema '{schema.CAPABILITY_SCHEMA}'"
        )
    if repo_raw.get(schema.KEY_NAME) != builtin.name:
        raise schema.SchemaValidationError(
            f"repo pack '{builtin.name}': name {repo_raw.get(schema.KEY_NAME)!r} "
            f"does not match '{builtin.name}'"
        )

    merged_red_lines = _merge_red_lines(
        builtin.name, builtin.data[schema.KEY_RED_LINES], repo_raw
    )

    builtin_strict = bool(builtin.data.get(schema.KEY_STRICT, False))
    merged_strict = builtin_strict
    for flag_key in (schema.KEY_STRICT, schema.KEY_CRITERIA_STRICT):
        if flag_key in repo_raw:
            flag_val = repo_raw[flag_key]
            if not isinstance(flag_val, bool):
                raise schema.SchemaValidationError(
                    f"repo pack '{builtin.name}': '{flag_key}' must be a boolean"
                )
            if builtin_strict and not flag_val:
                raise schema.PolicyViolationError(
                    f"repo pack '{builtin.name}': cannot disable built-in strict criteria mode"
                )
            merged_strict = merged_strict or flag_val

    builtin_bounds = builtin.data.get(schema.KEY_CRITERIA_BOUNDS, {})
    merged_bounds = copy.deepcopy(builtin_bounds)
    if schema.KEY_CRITERIA_BOUNDS in repo_raw and repo_raw[schema.KEY_CRITERIA_BOUNDS] is not None:
        merged_bounds = _merge_criteria_bounds(
            builtin.name, builtin_bounds, repo_raw[schema.KEY_CRITERIA_BOUNDS]
        )

    builtin_criteria = copy.deepcopy(builtin.data.get(schema.KEY_CRITERIA, {}))
    merged_criteria = builtin_criteria
    if schema.KEY_CRITERIA in repo_raw and repo_raw[schema.KEY_CRITERIA] is not None:
        if not isinstance(repo_raw[schema.KEY_CRITERIA], dict):
            raise schema.SchemaValidationError(
                f"repo pack '{builtin.name}': '{schema.KEY_CRITERIA}' must be a mapping"
            )
        merged_criteria = criteria.apply_overlay_to_criteria(
            builtin_criteria,
            repo_raw[schema.KEY_CRITERIA],
            defaults=builtin_criteria,
            bounds=merged_bounds,
            strict=merged_strict,
            source_label=f"{EXTENSION_LABEL_PREFIX}:{builtin.name}",
        )

    merged_refs = list(builtin.data.get(schema.KEY_REFERENCES, []))
    merged_ref_paths = dict(builtin.reference_paths)
    if schema.KEY_REFERENCES in repo_raw and repo_raw[schema.KEY_REFERENCES] is not None:
        raw_refs = repo_raw[schema.KEY_REFERENCES]
        if not isinstance(raw_refs, list):
            raise schema.SchemaValidationError(
                f"repo pack '{builtin.name}': '{schema.KEY_REFERENCES}' must be a list"
            )
        for ref in raw_refs:
            try:
                norm_ref = workspace_paths.validate_path(ref)
            except workspace_paths.WorkspaceError as exc:
                raise schema.SchemaValidationError(
                    f"repo pack '{builtin.name}': {schema.KEY_REFERENCES}: {exc}"
                ) from exc
            if norm_ref in builtin.reference_paths:
                # Allow full-copy extensions that re-list a built-in ref, but refuse
                # shadowing a built-in reference file with a repo-local replacement.
                repo_candidate = schema.resolve_confined_path(
                    repo_pack_dir, norm_ref, f"{schema.KEY_REFERENCES}:{norm_ref}"
                )
                if repo_candidate.exists():
                    raise schema.PolicyViolationError(
                        f"repo pack '{builtin.name}': cannot shadow built-in reference '{norm_ref}'"
                    )
                continue
            target = schema.resolve_confined_path(
                repo_pack_dir, norm_ref, f"{schema.KEY_REFERENCES}:{norm_ref}"
            )
            if check_reference_files and not target.is_file():
                raise schema.SchemaValidationError(
                    f"repo pack '{builtin.name}': reference '{norm_ref}' does not exist in '{repo_pack_dir}'"
                )
            if norm_ref not in merged_refs:
                merged_refs.append(norm_ref)
            merged_ref_paths[norm_ref] = (schema.SOURCE_REPO, target)

    merged_raw = copy.deepcopy(builtin.data)
    for immutable_key in (schema.KEY_SKILL, schema.KEY_KIND):
        if immutable_key in repo_raw and repo_raw[immutable_key] != builtin.data[immutable_key]:
            raise schema.PolicyViolationError(
                f"repo pack '{builtin.name}': cannot change built-in '{immutable_key}' "
                f"from {builtin.data[immutable_key]!r} to {repo_raw[immutable_key]!r}"
            )
    if schema.KEY_RISK_TIER in repo_raw:
        repo_risk = repo_raw[schema.KEY_RISK_TIER]
        if repo_risk not in schema.VALID_RISK_TIERS:
            raise schema.SchemaValidationError(
                f"repo pack '{builtin.name}': '{schema.KEY_RISK_TIER}' must be one of "
                f"{sorted(schema.VALID_RISK_TIERS)}"
            )
        base_risk = builtin.data[schema.KEY_RISK_TIER]
        if schema.RISK_TIER_RANK[repo_risk] < schema.RISK_TIER_RANK[base_risk]:
            raise schema.PolicyViolationError(
                f"repo pack '{builtin.name}': cannot lower built-in '{schema.KEY_RISK_TIER}' "
                f"from '{base_risk}' to '{repo_risk}'"
            )
        merged_raw[schema.KEY_RISK_TIER] = repo_risk
    if schema.KEY_SNAPSHOT in repo_raw:
        base_snap = builtin.data.get(schema.KEY_SNAPSHOT, "")
        repo_snap = repo_raw[schema.KEY_SNAPSHOT]
        norm_snap = "" if repo_snap is None else repo_snap
        if not isinstance(norm_snap, str):
            raise schema.SchemaValidationError(
                f"repo pack '{builtin.name}': '{schema.KEY_SNAPSHOT}' must be a string"
            )
        if base_snap and norm_snap.strip() != base_snap:
            raise schema.PolicyViolationError(
                f"repo pack '{builtin.name}': cannot replace or clear built-in '{schema.KEY_SNAPSHOT}'"
            )
        merged_raw[schema.KEY_SNAPSHOT] = norm_snap

    repo_title_overridden = False
    for scalar_key in (
        schema.KEY_VERSION,
        schema.KEY_TITLE,
        schema.KEY_DESCRIPTION,
    ):
        if scalar_key in repo_raw:
            if scalar_key == schema.KEY_TITLE and repo_raw[scalar_key] != builtin.data[schema.KEY_TITLE]:
                repo_title_overridden = True
            merged_raw[scalar_key] = copy.deepcopy(repo_raw[scalar_key])

    if schema.KEY_TRIGGERS in repo_raw:
        merged_raw[schema.KEY_TRIGGERS] = _merge_triggers(
            builtin.name, merged_raw[schema.KEY_TRIGGERS], repo_raw[schema.KEY_TRIGGERS]
        )

    if schema.KEY_SCOPE in repo_raw:
        merged_raw[schema.KEY_SCOPE] = _merge_scope(
            builtin.name, merged_raw[schema.KEY_SCOPE], repo_raw[schema.KEY_SCOPE]
        )

    if schema.KEY_VERIFICATION in repo_raw:
        merged_raw[schema.KEY_VERIFICATION] = _merge_verification(
            builtin.name, merged_raw[schema.KEY_VERIFICATION], repo_raw[schema.KEY_VERIFICATION]
        )

    if schema.KEY_TOOLS_REQUIRED in repo_raw:
        repo_tools = repo_raw[schema.KEY_TOOLS_REQUIRED]
        if not isinstance(repo_tools, list):
            raise schema.SchemaValidationError(
                f"repo pack '{builtin.name}': '{schema.KEY_TOOLS_REQUIRED}' must be a list"
            )
        combined_tools = list(merged_raw[schema.KEY_TOOLS_REQUIRED])
        for tool in repo_tools:
            if tool not in combined_tools:
                combined_tools.append(tool)
        merged_raw[schema.KEY_TOOLS_REQUIRED] = combined_tools

    if schema.KEY_METADATA in repo_raw and isinstance(repo_raw[schema.KEY_METADATA], dict):
        next_meta = copy.deepcopy(merged_raw.get(schema.KEY_METADATA, {}))
        next_meta.update(copy.deepcopy(repo_raw[schema.KEY_METADATA]))
        merged_raw[schema.KEY_METADATA] = next_meta
    elif schema.KEY_METADATA in repo_raw:
        merged_raw[schema.KEY_METADATA] = repo_raw[schema.KEY_METADATA]

    if schema.KEY_DELIVERY in repo_raw:
        merged_delivery = _merge_delivery(
            builtin.name,
            builtin.data.get(schema.KEY_DELIVERY),
            repo_raw[schema.KEY_DELIVERY],
        )
        if merged_delivery or repo_raw[schema.KEY_DELIVERY] is not None:
            merged_raw[schema.KEY_DELIVERY] = merged_delivery

    merged_raw[schema.KEY_RED_LINES] = merged_red_lines
    merged_raw[schema.KEY_CRITERIA] = merged_criteria
    merged_raw[schema.KEY_CRITERIA_BOUNDS] = merged_bounds
    merged_raw[schema.KEY_STRICT] = merged_strict
    merged_raw[schema.KEY_REFERENCES] = merged_refs

    normalized = schema.validate_capability_manifest(
        merged_raw,
        expected_name=builtin.name,
        skills_dir=skills_dir,
    )
    return LoadedPack(
        name=builtin.name,
        source=schema.SOURCE_BUILTIN,
        sources=(schema.SOURCE_BUILTIN, schema.SOURCE_REPO),
        pack_dir=builtin.pack_dir,
        repo_pack_dir=repo_pack_dir,
        manifest_path=builtin.manifest_path,
        repo_manifest_path=repo_manifest_path,
        data=normalized,
        reference_paths=merged_ref_paths,
        builtin_red_line_ids=builtin.builtin_red_line_ids,
        repo_title_overridden=repo_title_overridden,
    )


def _iter_pack_dirs(root: Path) -> list[tuple[str, Path]]:
    if not root.is_dir():
        return []
    entries: list[tuple[str, Path]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if child.name.startswith("_"):
            continue
        if child.is_symlink():
            raise schema.SchemaValidationError(
                f"{child}: symbolic link pack directories are not allowed"
            )
        if not child.is_dir():
            continue
        manifest = child / schema.PACK_FILENAME
        if manifest.is_symlink() or manifest.is_file():
            entries.append((child.name, manifest))
    return entries


def discover_packs(
    *,
    builtin_dir: Path | None = None,
    repo_dir: Path | None = None,
    skills_dir: Path | None = None,
    check_reference_files: bool = True,
) -> dict[str, LoadedPack]:
    """Discover and merge built-in and repository capability packs."""
    resolved_builtin = builtin_dir if builtin_dir is not None else schema.default_builtin_dir()
    packs: dict[str, LoadedPack] = {}

    for pack_name, manifest in _iter_pack_dirs(resolved_builtin):
        pack = _load_single_standalone(
            manifest,
            resolved_builtin,
            pack_name,
            schema.SOURCE_BUILTIN,
            skills_dir=skills_dir,
            check_reference_files=check_reference_files,
        )
        packs[pack.name] = pack

    if repo_dir is not None:
        repo_caps_rel = f"{schema.REPO_CONFIG_DIR}/{schema.CAPABILITIES_SUBDIR}"
        linked = schema.find_symlink_component(repo_dir, repo_caps_rel)
        if linked is not None:
            raise schema.SchemaValidationError(
                f"{repo_dir / repo_caps_rel}: '{linked}' is a symbolic link and cannot be followed"
            )
        repo_caps_dir = repo_dir / repo_caps_rel
        for pack_name, manifest in _iter_pack_dirs(repo_caps_dir):
            if pack_name in packs:
                repo_raw = schema.load_yaml_mapping(manifest, root=repo_caps_dir)
                packs[pack_name] = merge_repo_extension(
                    packs[pack_name],
                    repo_raw,
                    manifest.parent,
                    manifest,
                    skills_dir=skills_dir,
                    check_reference_files=check_reference_files,
                )
            else:
                pack = _load_single_standalone(
                    manifest,
                    repo_caps_dir,
                    pack_name,
                    schema.SOURCE_REPO,
                    skills_dir=skills_dir,
                    check_reference_files=check_reference_files,
                )
                packs[pack.name] = pack

    return packs


def get_pack(
    name: str,
    *,
    builtin_dir: Path | None = None,
    repo_dir: Path | None = None,
    skills_dir: Path | None = None,
    check_reference_files: bool = True,
) -> LoadedPack:
    """Load a single capability pack by name or raise `PackNotFoundError`."""
    packs = discover_packs(
        builtin_dir=builtin_dir,
        repo_dir=repo_dir,
        skills_dir=skills_dir,
        check_reference_files=check_reference_files,
    )
    if name not in packs:
        available = sorted(packs.keys())
        raise schema.PackNotFoundError(
            f"capability pack '{name}' not found (available: {available})"
        )
    return packs[name]


def enabled_triggers_for(pack_data: Mapping[str, Any]) -> list[str]:
    """Return sorted trigger names that are enabled in `pack_data`."""
    triggers = pack_data.get(schema.KEY_TRIGGERS, {})
    enabled: list[str] = []
    if triggers.get(schema.TRIGGER_CHAT) is True:
        enabled.append(schema.TRIGGER_CHAT)
    sched = triggers.get(schema.TRIGGER_SCHEDULE)
    if isinstance(sched, Mapping) and sched.get(schema.KEY_ENABLED) is True:
        enabled.append(schema.TRIGGER_SCHEDULE)
    events = triggers.get(schema.KEY_EVENTS)
    if isinstance(events, list) and events:
        enabled.append(schema.TRIGGER_EVENT)
    pr_val = triggers.get(schema.TRIGGER_PR)
    if pr_val is True or (isinstance(pr_val, Mapping) and pr_val.get(schema.KEY_ENABLED) is True):
        enabled.append(schema.TRIGGER_PR)
    return enabled


def list_packs(
    *,
    builtin_dir: Path | None = None,
    repo_dir: Path | None = None,
    runtime_overlay_dir: Path | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """Return summary dicts for all discovered packs, optionally filtered by `kind`."""
    if kind is not None and kind not in schema.VALID_KINDS:
        raise schema.SchemaValidationError(
            f"invalid kind '{kind}' (allowed: {sorted(schema.VALID_KINDS)})"
        )
    packs = discover_packs(builtin_dir=builtin_dir, repo_dir=repo_dir)
    rows: list[dict[str, Any]] = []
    for name in sorted(packs.keys()):
        pack = packs[name]
        if kind is not None and pack.data[schema.KEY_KIND] != kind:
            continue
        merged = criteria.merge_criteria(
            pack.data,
            repo_dir=repo_dir,
            runtime_overlay_dir=runtime_overlay_dir,
        )
        rows.append({
            schema.KEY_NAME: pack.name,
            schema.KEY_VERSION: pack.data[schema.KEY_VERSION],
            schema.KEY_KIND: pack.data[schema.KEY_KIND],
            schema.KEY_TITLE: pack.data[schema.KEY_TITLE],
            schema.KEY_RISK_TIER: pack.data[schema.KEY_RISK_TIER],
            schema.KEY_SKILL: pack.data[schema.KEY_SKILL],
            schema.KEY_SOURCE: pack.source,
            KEY_SOURCES: list(pack.sources),
            KEY_REPO_EXTENDED: len(pack.sources) > 1,
            KEY_CRITERIA_REVISION: merged.revision,
            KEY_ENABLED_TRIGGERS: enabled_triggers_for(pack.data),
        })
    return rows


def validate_all(
    *,
    builtin_dir: Path | None = None,
    repo_dir: Path | None = None,
    skills_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate built-in packs, repo packs, criteria overlays, blueprint, and intent."""
    resolved_builtin = builtin_dir if builtin_dir is not None else schema.default_builtin_dir()
    errors: list[str] = []
    policy_errors: list[str] = []
    warnings: list[str] = []
    packs: dict[str, LoadedPack] = {}
    packs_checked = 0

    try:
        builtin_entries = _iter_pack_dirs(resolved_builtin)
    except schema.SchemaValidationError as exc:
        builtin_entries = []
        errors.append(str(exc))

    for pack_name, manifest in builtin_entries:
        packs_checked += 1
        try:
            packs[pack_name] = _load_single_standalone(
                manifest,
                resolved_builtin,
                pack_name,
                schema.SOURCE_BUILTIN,
                skills_dir=skills_dir,
                check_reference_files=True,
            )
        except schema.PolicyViolationError as exc:
            policy_errors.extend(f"{manifest}: {msg}" for msg in exc.errors)
        except schema.SchemaValidationError as exc:
            errors.extend(f"{manifest}: {msg}" for msg in exc.errors)

    criteria_files_checked = 0
    blueprint_checked = False
    intent_checked = False

    if repo_dir is not None:
        repo_caps_rel = f"{schema.REPO_CONFIG_DIR}/{schema.CAPABILITIES_SUBDIR}"
        linked_caps = schema.find_symlink_component(repo_dir, repo_caps_rel)
        if linked_caps is not None:
            errors.append(
                f"{repo_dir / repo_caps_rel}: '{linked_caps}' is a symbolic link and cannot be followed"
            )
        else:
            repo_caps_dir = repo_dir / repo_caps_rel
            try:
                repo_entries = _iter_pack_dirs(repo_caps_dir)
            except schema.SchemaValidationError as exc:
                repo_entries = []
                errors.append(str(exc))
            for pack_name, manifest in repo_entries:
                packs_checked += 1
                try:
                    if pack_name in packs:
                        repo_raw = schema.load_yaml_mapping(manifest, root=repo_caps_dir)
                        packs[pack_name] = merge_repo_extension(
                            packs[pack_name],
                            repo_raw,
                            manifest.parent,
                            manifest,
                            skills_dir=skills_dir,
                            check_reference_files=True,
                        )
                    else:
                        packs[pack_name] = _load_single_standalone(
                            manifest,
                            repo_caps_dir,
                            pack_name,
                            schema.SOURCE_REPO,
                            skills_dir=skills_dir,
                            check_reference_files=True,
                        )
                except schema.PolicyViolationError as exc:
                    policy_errors.extend(f"{manifest}: {msg}" for msg in exc.errors)
                except schema.SchemaValidationError as exc:
                    errors.extend(f"{manifest}: {msg}" for msg in exc.errors)

        repo_crit_rel = f"{schema.REPO_CONFIG_DIR}/{schema.CRITERIA_SUBDIR}"
        linked_crit = schema.find_symlink_component(repo_dir, repo_crit_rel)
        if linked_crit is not None:
            errors.append(
                f"{repo_dir / repo_crit_rel}: '{linked_crit}' is a symbolic link and cannot be followed"
            )
        else:
            repo_crit_dir = repo_dir / repo_crit_rel
            if repo_crit_dir.is_dir():
                for child in sorted(repo_crit_dir.iterdir(), key=lambda p: p.name):
                    if child.suffix.lower() not in schema.YAML_EXTENSIONS:
                        continue
                    criteria_files_checked += 1
                    pack_name = child.stem
                    try:
                        overlay_vals, _ = criteria.load_criteria_overlay_doc(child, root=repo_dir)
                        if pack_name in packs:
                            pack_data = packs[pack_name].data
                            defaults = pack_data.get(schema.KEY_CRITERIA, {})
                            criteria.apply_overlay_to_criteria(
                                copy.deepcopy(defaults),
                                overlay_vals,
                                defaults=defaults,
                                bounds=pack_data.get(schema.KEY_CRITERIA_BOUNDS, {}),
                                strict=bool(pack_data.get(schema.KEY_STRICT, False)),
                                source_label=str(child),
                            )
                        else:
                            warnings.append(
                                f"{child}: no loaded capability pack named '{pack_name}'"
                            )
                    except schema.PolicyViolationError as exc:
                        policy_errors.extend(exc.errors)
                    except schema.SchemaValidationError as exc:
                        errors.extend(exc.errors)

        bp_rel = f"{schema.REPO_CONFIG_DIR}/{schema.BLUEPRINT_FILENAME}"
        bp_path = repo_dir / bp_rel
        linked_bp = schema.find_symlink_component(repo_dir, bp_rel)
        if linked_bp is not None:
            errors.append(
                f"{bp_path}: '{linked_bp}' is a symbolic link and cannot be followed"
            )
        elif bp_path.is_file():
            blueprint_checked = True
            try:
                blueprint.load_blueprint(bp_path, root=repo_dir)
            except schema.SchemaValidationError as exc:
                errors.extend(f"{bp_path}: {msg}" for msg in exc.errors)

        intent_rel = f"{schema.REPO_CONFIG_DIR}/{schema.INTENT_FILENAME}"
        intent_path = repo_dir / intent_rel
        linked_intent = schema.find_symlink_component(repo_dir, intent_rel)
        if linked_intent is not None:
            errors.append(
                f"{intent_path}: '{linked_intent}' is a symbolic link and cannot be followed"
            )
        elif intent_path.is_file():
            intent_checked = True
            try:
                blueprint.load_intent(intent_path, root=repo_dir)
            except schema.SchemaValidationError as exc:
                errors.extend(f"{intent_path}: {msg}" for msg in exc.errors)

    valid = not errors and not policy_errors
    return {
        KEY_VALID: valid,
        KEY_PACKS_CHECKED: packs_checked,
        KEY_PACKS: sorted(packs.keys()),
        KEY_CRITERIA_FILES_CHECKED: criteria_files_checked,
        KEY_BLUEPRINT_CHECKED: blueprint_checked,
        KEY_INTENT_CHECKED: intent_checked,
        KEY_ERRORS: errors,
        KEY_POLICY_ERRORS: policy_errors,
        KEY_WARNINGS: warnings,
    }
