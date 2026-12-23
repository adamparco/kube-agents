"""Schema constants, errors, path checks, and validators for capability packs."""

from __future__ import annotations

import copy
import datetime
import math
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import workspace_paths
import yaml

# Schema identifiers shared across P3 payloads and manifests.
CAPABILITY_SCHEMA = "kube-agents.capability/v1"
CAPABILITY_RUN_SCHEMA = "kube-agents.capability-run/v1"
CAPABILITY_RESULT_SCHEMA = "kube-agents.capability-result/v1"
BLUEPRINT_SCHEMA = "kube-agents.blueprint/v1"
BLUEPRINT_DIFF_SCHEMA = "kube-agents.blueprint-diff/v1"
CRITERIA_OVERLAY_SCHEMA = "kube-agents.criteria/v1"
SIGNAL_SCHEMA = "kube-agents.signal/v1"
SNAPSHOT_SCHEMA = "kube-agents.snapshot/v1"

# Process exit codes shared with the CLI entrypoint.
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_INVALID = 2
EXIT_POLICY_REFUSED = 3

# Filesystem layout constants.
PLATFORM_ROOT_DEPTH = 3
PACK_FILENAME = "capability.yaml"
SKILL_FILENAME = "SKILL.md"
REPO_CONFIG_DIR = ".kube-agents"
CAPABILITIES_SUBDIR = "capabilities"
CRITERIA_SUBDIR = "criteria"
BLUEPRINT_FILENAME = "blueprint.yaml"
INTENT_FILENAME = "intent.yaml"
SKILLS_SUBDIR = "skills"
YAML_EXTENSIONS = frozenset({".yaml", ".yml"})
DEFAULT_ENCODING = "utf-8"

# Digest and naming bounds.
CRITERIA_REVISION_HEX_LEN = 16
MIN_PACK_VERSION = 1
CRON_FIELD_COUNT = 5
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\Z")
RED_LINE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}\Z")
SUBJECT_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}\Z")

# Enumerated domain values.
KIND_AUDIT = "audit"
KIND_ADVISORY = "advisory"
KIND_RESPONDER = "responder"
KIND_TRANSFORMER = "transformer"
KIND_PREFLIGHT = "preflight"
KIND_OPTIMIZER = "optimizer"
VALID_KINDS = frozenset({
    KIND_AUDIT,
    KIND_ADVISORY,
    KIND_RESPONDER,
    KIND_TRANSFORMER,
    KIND_PREFLIGHT,
    KIND_OPTIMIZER,
})
SILENT_ON_CLEAN_KINDS = frozenset({KIND_AUDIT, KIND_ADVISORY, KIND_OPTIMIZER, KIND_TRANSFORMER})

RISK_TIER_RANK: dict[str, int] = {
    "low": 0,
    "medium": 1,
    "high": 2,
    "critical": 3,
}
VALID_RISK_TIERS = frozenset(RISK_TIER_RANK.keys())
SCOPE_DEFAULT_FLEET = "fleet"
# Higher rank means narrower default execution scope.
SCOPE_DEFAULT_RANK: dict[str, int] = {
    SCOPE_DEFAULT_FLEET: 0,
    "cluster": 1,
    "namespace": 2,
    "pr": 3,
}
VALID_SCOPE_DEFAULTS = frozenset(SCOPE_DEFAULT_RANK.keys())
VERIFICATION_MODE_ADVISORY = "advisory"
# Higher rank means stricter verification / less automated write authority.
VERIFICATION_MODE_RANK: dict[str, int] = {
    "automerge-eligible": 0,
    "pre-pr": 1,
    VERIFICATION_MODE_ADVISORY: 2,
}
VALID_VERIFICATION_MODES = frozenset(VERIFICATION_MODE_RANK.keys())

TRIGGER_CHAT = "chat"
TRIGGER_SCHEDULE = "schedule"
TRIGGER_EVENT = "event"
TRIGGER_PR = "pr"
VALID_TRIGGERS = frozenset({TRIGGER_CHAT, TRIGGER_SCHEDULE, TRIGGER_EVENT, TRIGGER_PR})

WILDCARD_TOKEN = "*"
VALID_SIGNAL_KINDS = frozenset({
    "alert",
    "k8s-event",
    "drift",
    "schedule",
    "pr-event",
    "advisory",
    "manual",
})
VALID_EVENT_RULE_KINDS = VALID_SIGNAL_KINDS | frozenset({WILDCARD_TOKEN})
VALID_SIGNAL_STATES = frozenset({"firing", "resolved", "info"})

SEVERITY_UNKNOWN = "unknown"
SEVERITY_INFO = "info"
SEVERITY_WARNING = "warning"
SEVERITY_CRITICAL = "critical"
SEVERITY_RANK: dict[str, int] = {
    SEVERITY_UNKNOWN: 0,
    SEVERITY_INFO: 1,
    SEVERITY_WARNING: 2,
    SEVERITY_CRITICAL: 3,
}
VALID_SEVERITIES = frozenset(SEVERITY_RANK.keys())

STATUS_CLEAN = "clean"
STATUS_FINDINGS = "findings"
STATUS_ERROR = "error"
VALID_RUN_STATUSES = frozenset({STATUS_CLEAN, STATUS_FINDINGS, STATUS_ERROR})

SOURCE_BUILTIN = "builtin"
SOURCE_REPO = "repo"
VALID_PACK_SOURCES = frozenset({SOURCE_BUILTIN, SOURCE_REPO})

# Key sets for capability.yaml validation.
KEY_SCHEMA = "schema"
KEY_NAME = "name"
KEY_VERSION = "version"
KEY_KIND = "kind"
KEY_TITLE = "title"
KEY_DESCRIPTION = "description"
KEY_SKILL = "skill"
KEY_REFERENCES = "references"
KEY_TRIGGERS = "triggers"
KEY_SCOPE = "scope"
KEY_CRITERIA = "criteria"
KEY_CRITERIA_BOUNDS = "criteria_bounds"
KEY_CRITERIA_STRICT = "criteria_strict"
KEY_STRICT = "strict"
KEY_RED_LINES = "red_lines"
KEY_ADDITIONAL_RED_LINES = "additional_red_lines"
KEY_SNAPSHOT = "snapshot"
KEY_VERIFICATION = "verification"
KEY_RISK_TIER = "risk_tier"
KEY_TOOLS_REQUIRED = "tools_required"
KEY_METADATA = "metadata"
KEY_DELIVERY = "delivery"

KEY_ID = "id"
KEY_DEFAULT = "default"
KEY_ALLOW_OVERRIDE = "allow_override"
KEY_MODE = "mode"
KEY_REQUIRE_RECEIPTS = "require_receipts"
KEY_INVARIANTS = "invariants"
KEY_ENABLED = "enabled"
KEY_PATHS = "paths"
KEY_CRON = "cron"
KEY_TIMEZONE = "timezone"
KEY_EVENTS = "events"
KEY_REASON = "reason"
KEY_REASONS = "reasons"
KEY_REASON_REGEX = "reason_regex"
KEY_SEVERITY_MIN = "severity_min"
KEY_SOURCE = "source"
KEY_STATE = "state"
KEY_ADAPTER = "adapter"
KEY_LABELS = "labels"
KEY_LABEL_ANY = "label_any"
KEY_NAMESPACES = "namespaces"

KEY_GROUP_BY = "group_by"
KEY_TARGET_REPO = "target_repo"
KEY_MAX_OPEN_PRS = "max_open_prs"
KEY_MAX_OPEN_ISSUES = "max_open_issues"
KEY_MAX_PRS_PER_RUN = "max_prs_per_run"
KEY_MAX_ISSUES_PER_RUN = "max_issues_per_run"
KEY_MAX_CLUSTERS_PER_PR = "max_clusters_per_pr"
KEY_MAX_FINDINGS_PER_RUN = "max_findings_per_run"
KEY_COOLDOWN_HOURS = "cooldown_hours"
KEY_WAVES = "waves"
KEY_SHARD_BY = "shard_by"

DELIVERY_MODE_ROLLUP_ISSUE = "rollup-issue"
DELIVERY_MODE_WAVE_PR = "wave-pr"
DELIVERY_MODE_SINGLE_PR = "single-pr"
# Higher rank means narrower / less automated delivery fan-out.
DELIVERY_MODE_RANK: dict[str, int] = {
    DELIVERY_MODE_WAVE_PR: 0,
    DELIVERY_MODE_SINGLE_PR: 1,
    DELIVERY_MODE_ROLLUP_ISSUE: 2,
}
VALID_DELIVERY_MODES = frozenset(DELIVERY_MODE_RANK.keys())
VALID_DELIVERY_GROUP_BY = frozenset({"fleet", "repo", "cohort", "region", "rule"})
VALID_DELIVERY_TARGET_REPO = frozenset({"primary-gitops", "owning-repo"})
VALID_DELIVERY_SHARD_BY = frozenset({"none", "cluster", "project", "region"})
DELIVERY_CAP_KEYS: tuple[str, ...] = (
    KEY_MAX_OPEN_PRS,
    KEY_MAX_OPEN_ISSUES,
    KEY_MAX_PRS_PER_RUN,
    KEY_MAX_ISSUES_PER_RUN,
    KEY_MAX_CLUSTERS_PER_PR,
    KEY_MAX_FINDINGS_PER_RUN,
)
ALLOWED_DELIVERY_KEYS = frozenset({
    KEY_MODE,
    KEY_GROUP_BY,
    KEY_TARGET_REPO,
    KEY_COOLDOWN_HOURS,
    KEY_WAVES,
    KEY_SHARD_BY,
    *DELIVERY_CAP_KEYS,
})

KEY_BOUND_TYPE = "type"
KEY_BOUND_MIN = "min"
KEY_BOUND_MAX = "max"
KEY_BOUND_ENUM = "enum"
KEY_BOUND_LOCKED = "locked"
KEY_BOUND_MIN_ITEMS = "min_items"
KEY_BOUND_MAX_ITEMS = "max_items"
KEY_BOUND_PATTERN = "pattern"

REQUIRED_CAPABILITY_KEYS = frozenset({
    KEY_SCHEMA,
    KEY_NAME,
    KEY_VERSION,
    KEY_KIND,
    KEY_TITLE,
    KEY_DESCRIPTION,
    KEY_SKILL,
    KEY_TRIGGERS,
    KEY_RED_LINES,
    KEY_RISK_TIER,
})
ALLOWED_CAPABILITY_KEYS = REQUIRED_CAPABILITY_KEYS | frozenset({
    KEY_REFERENCES,
    KEY_SCOPE,
    KEY_CRITERIA,
    KEY_CRITERIA_BOUNDS,
    KEY_CRITERIA_STRICT,
    KEY_STRICT,
    KEY_ADDITIONAL_RED_LINES,
    KEY_SNAPSHOT,
    KEY_VERIFICATION,
    KEY_TOOLS_REQUIRED,
    KEY_METADATA,
    KEY_DELIVERY,
})
REQUIRED_EXTENSION_KEYS = frozenset({KEY_SCHEMA, KEY_NAME})

ALLOWED_TRIGGER_KEYS = frozenset({
    TRIGGER_CHAT,
    TRIGGER_SCHEDULE,
    KEY_EVENTS,
    TRIGGER_PR,
})
ALLOWED_PR_TRIGGER_KEYS = frozenset({KEY_ENABLED, KEY_PATHS})
ALLOWED_SCHEDULE_KEYS = frozenset({KEY_CRON, KEY_ENABLED, KEY_TIMEZONE})
ALLOWED_EVENT_RULE_KEYS = frozenset({
    KEY_KIND,
    KEY_REASON,
    KEY_REASONS,
    KEY_REASON_REGEX,
    KEY_SEVERITY_MIN,
    KEY_SOURCE,
    KEY_STATE,
    KEY_ADAPTER,
    KEY_LABELS,
    KEY_LABEL_ANY,
    KEY_NAMESPACES,
})
ALLOWED_SCOPE_KEYS = frozenset({KEY_DEFAULT, KEY_ALLOW_OVERRIDE})
ALLOWED_VERIFICATION_KEYS = frozenset({KEY_MODE, KEY_REQUIRE_RECEIPTS, KEY_INVARIANTS})
ALLOWED_RED_LINE_KEYS = frozenset({KEY_ID, KEY_DESCRIPTION})
ALLOWED_BOUND_KEYS = frozenset({
    KEY_BOUND_TYPE,
    KEY_BOUND_MIN,
    KEY_BOUND_MAX,
    KEY_BOUND_ENUM,
    KEY_BOUND_LOCKED,
    KEY_BOUND_MIN_ITEMS,
    KEY_BOUND_MAX_ITEMS,
    KEY_BOUND_PATTERN,
    KEY_DESCRIPTION,
})
VALID_BOUND_TYPES = frozenset({"bool", "int", "float", "number", "str", "list", "dict"})

# Keys rejected in repo extensions and criteria overlays so red_lines cannot be weakened.
FORBIDDEN_OVERRIDE_KEYS = frozenset({
    "disable_red_lines",
    "remove_red_lines",
    "override_red_lines",
    "skip_red_lines",
    "ignore_red_lines",
    "clear_red_lines",
})
FORBIDDEN_CRITERIA_KEYS = FORBIDDEN_OVERRIDE_KEYS | frozenset({KEY_RED_LINES})

# Cron field specifications: (label, min_value, max_value, aliases).
MONTH_ALIASES: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
DOW_ALIASES: dict[str, int] = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}
CRON_FIELDS: tuple[tuple[str, int, int, dict[str, int]], ...] = (
    ("minute", 0, 59, {}),
    ("hour", 0, 23, {}),
    ("day-of-month", 1, 31, {}),
    ("month", 1, 12, MONTH_ALIASES),
    ("day-of-week", 0, 7, DOW_ALIASES),
)
CRON_LIST_SEP = ","
CRON_STEP_SEP = "/"
CRON_RANGE_SEP = "-"
CRON_EVERY = "*"
CRON_MAX_SLASH_PARTS = 2
CRON_MAX_RANGE_PARTS = 2

# Error codes emitted by the CLI.
ERR_CODE_SCHEMA = "schema_validation_error"
ERR_CODE_POLICY = "policy_violation"
ERR_CODE_NOT_FOUND = "not_found"
ERR_CODE_RUNTIME = "runtime_error"

UTC_Z_SUFFIX = "Z"
UTC_OFFSET_SUFFIX = "+00:00"
DOT_SEP = "."


class CapabilityError(Exception):
    """Base error for capability runtime operations."""

    exit_code: int = EXIT_ERROR
    error_code: str = ERR_CODE_RUNTIME

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors: list[str] = list(errors) if errors is not None else [message]


class SchemaValidationError(CapabilityError):
    """Raised when a manifest, overlay, blueprint, or CLI payload fails validation."""

    exit_code: int = EXIT_INVALID
    error_code: str = ERR_CODE_SCHEMA


class PolicyViolationError(CapabilityError):
    """Raised when an input attempts to weaken red_lines, bounds, or locked policy."""

    exit_code: int = EXIT_POLICY_REFUSED
    error_code: str = ERR_CODE_POLICY


class PackNotFoundError(CapabilityError):
    """Raised when a named capability pack cannot be located."""

    exit_code: int = EXIT_INVALID
    error_code: str = ERR_CODE_NOT_FOUND


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """SafeLoader subclass that rejects duplicate mapping keys to block shadowing."""


def _construct_unique_mapping(
    loader: _UniqueKeySafeLoader,
    node: yaml.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            seen = key in mapping
        except TypeError as exc:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"unhashable key: {key!r}",
                key_node.start_mark,
            ) from exc
        if seen:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"duplicate key: {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


INSTALLED_PLATFORM_ROOTS = (
    Path("/opt/data/profiles/platform"),
    Path("/opt/platform-template"),
    Path("/opt/defaults"),
)


def default_platform_dir() -> Path:
    """Return the platform directory containing `capabilities/` and `skills/`."""
    return Path(__file__).resolve().parents[PLATFORM_ROOT_DEPTH]


def default_builtin_dir() -> Path:
    """Return the default built-in capabilities directory."""
    env_dir = os.environ.get("CAPABILITIES_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    primary = default_platform_dir() / CAPABILITIES_SUBDIR
    if primary.is_dir():
        return primary
    for root in INSTALLED_PLATFORM_ROOTS:
        cand = root / CAPABILITIES_SUBDIR
        if cand.is_dir():
            return cand
    return primary


def default_skills_dir() -> Path:
    """Return the default platform skills directory."""
    primary = default_platform_dir() / SKILLS_SUBDIR
    if primary.is_dir():
        return primary
    for root in INSTALLED_PLATFORM_ROOTS:
        cand = root / SKILLS_SUBDIR
        if cand.is_dir():
            return cand
    return primary


def utc_now_iso(now: datetime.datetime | None = None) -> str:
    """Format a UTC timestamp as RFC 3339 with a trailing `Z`."""
    current = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=datetime.timezone.utc)
    else:
        current = current.astimezone(datetime.timezone.utc)
    return current.replace(microsecond=0).isoformat().replace(UTC_OFFSET_SUFFIX, UTC_Z_SUFFIX)


def normalize_for_json(value: Any) -> Any:
    """Convert YAML-loaded values (such as date/datetime) into JSON-safe primitives."""
    if isinstance(value, datetime.datetime):
        return utc_now_iso(value)
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): normalize_for_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize_for_json(item) for item in value]
    return value


def is_strict_int(value: Any) -> bool:
    """True when `value` is an `int` and not a `bool`."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_strict_number(value: Any) -> bool:
    """True when `value` is a finite `int` or `float` and not a `bool`."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def values_equal(left: Any, right: Any) -> bool:
    """Compare two values without conflating booleans with integers."""
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(values_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        return all(values_equal(a, b) for a, b in zip(left, right))
    return bool(left == right)


def safe_yaml_load(text: str, source_label: str) -> Any:
    """Parse YAML safely while rejecting duplicate mapping keys."""
    try:
        return yaml.load(text, Loader=_UniqueKeySafeLoader)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise SchemaValidationError(f"{source_label}: invalid YAML ({exc})") from exc


def find_symlink_component(root: Path, rel_posix: str) -> str | None:
    """Return the first symlinked relative path segment under `root`, or None."""
    current = root
    for part in rel_posix.split("/"):
        if not part:
            continue
        current = current / part
        if current.is_symlink():
            return str(current.relative_to(root).as_posix())
    return None


def resolve_confined_path(root: Path, raw_rel: Any, label: str) -> Path:
    """Validate and resolve `raw_rel` inside `root` without traversal or symlinks."""
    try:
        normalized = workspace_paths.validate_path(raw_rel)
    except workspace_paths.WorkspaceError as exc:
        raise SchemaValidationError(f"{label}: {exc}") from exc
    linked = find_symlink_component(root, normalized)
    if linked is not None:
        raise SchemaValidationError(
            f"{label}: '{linked}' is a symbolic link and cannot be followed"
        )
    candidate = root / normalized
    root_resolved = root.resolve()
    candidate_resolved = candidate.resolve()
    if not candidate_resolved.is_relative_to(root_resolved):
        raise SchemaValidationError(
            f"{label}: '{raw_rel}' resolves outside '{root_resolved}'"
        )
    return candidate_resolved


def load_yaml_file(path: Path, *, root: Path | None = None) -> Any:
    """Read and parse a YAML file, optionally verifying containment inside `root`."""
    target = path
    if root is not None:
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError as exc:
            raise SchemaValidationError(
                f"{path}: lies outside allowed root '{root}'"
            ) from exc
        target = resolve_confined_path(root, rel, str(path))
    elif path.is_symlink():
        raise SchemaValidationError(f"{path}: symbolic links are not allowed")
    try:
        text = target.read_text(encoding=DEFAULT_ENCODING)
    except (OSError, UnicodeDecodeError) as exc:
        raise SchemaValidationError(f"{path}: unreadable ({exc})") from exc
    return safe_yaml_load(text, str(path))


def load_yaml_mapping(path: Path, *, root: Path | None = None) -> dict[str, Any]:
    """Load a YAML file and require its top-level value to be a mapping."""
    data = load_yaml_file(path, root=root)
    if not isinstance(data, dict):
        raise SchemaValidationError(f"{path}: expected a YAML mapping at top level")
    return data


def _parse_cron_atom(
    token: str,
    min_val: int,
    max_val: int,
    aliases: dict[str, int],
) -> int | None:
    lowered = token.lower()
    if lowered in aliases:
        return aliases[lowered]
    if not token.isdigit():
        return None
    parsed = int(token)
    if min_val <= parsed <= max_val:
        return parsed
    return None


def validate_cron_expression(expr: Any) -> str | None:
    """Return an error string if `expr` is not a valid 5-field cron expression."""
    if not isinstance(expr, str) or not expr.strip():
        return "must be a non-empty 5-field cron string"
    parts = expr.strip().split()
    if len(parts) != CRON_FIELD_COUNT:
        return f"expected {CRON_FIELD_COUNT} cron fields, got {len(parts)}"
    for raw_field, (label, min_val, max_val, aliases) in zip(parts, CRON_FIELDS):
        span = max_val - min_val + 1
        items = raw_field.split(CRON_LIST_SEP)
        for item in items:
            if not item:
                return f"empty list element in cron {label} field '{raw_field}'"
            slash_parts = item.split(CRON_STEP_SEP)
            if len(slash_parts) > CRON_MAX_SLASH_PARTS:
                return f"invalid step syntax in cron {label} field '{raw_field}'"
            base = slash_parts[0]
            if len(slash_parts) == CRON_MAX_SLASH_PARTS:
                step_str = slash_parts[1]
                if not step_str.isdigit():
                    return f"invalid step '{step_str}' in cron {label} field"
                step = int(step_str)
                if step < 1 or step > span:
                    return f"step {step} out of range 1..{span} in cron {label} field"
            if base == CRON_EVERY:
                continue
            if CRON_RANGE_SEP in base:
                range_parts = base.split(CRON_RANGE_SEP)
                if len(range_parts) != CRON_MAX_RANGE_PARTS:
                    return f"invalid range '{base}' in cron {label} field"
                start = _parse_cron_atom(range_parts[0], min_val, max_val, aliases)
                end = _parse_cron_atom(range_parts[1], min_val, max_val, aliases)
                if start is None or end is None or start > end:
                    return (
                        f"range '{base}' out of bounds {min_val}..{max_val} "
                        f"in cron {label} field"
                    )
                continue
            atom = _parse_cron_atom(base, min_val, max_val, aliases)
            if atom is None:
                return (
                    f"value '{base}' out of bounds {min_val}..{max_val} "
                    f"in cron {label} field"
                )
    return None


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_red_lines_list(raw: Any, prefix: str) -> tuple[list[dict[str, str]], list[str]]:
    """Validate a `red_lines` list and return normalized entries plus errors."""
    errors: list[str] = []
    normalized: list[dict[str, str]] = []
    if not isinstance(raw, list):
        return normalized, [f"{prefix}: must be a list of {{id, description}} mappings"]
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw):
        loc = f"{prefix}[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{loc}: must be a mapping")
            continue
        unknown = sorted(set(item.keys()) - ALLOWED_RED_LINE_KEYS)
        if unknown:
            errors.append(f"{loc}: unknown keys {unknown}")
        rl_id = item.get(KEY_ID)
        desc = item.get(KEY_DESCRIPTION)
        if not isinstance(rl_id, str) or not RED_LINE_ID_RE.fullmatch(rl_id):
            errors.append(f"{loc}.{KEY_ID}: must match {RED_LINE_ID_RE.pattern}")
        elif rl_id in seen_ids:
            errors.append(f"{loc}.{KEY_ID}: duplicate red_line id '{rl_id}'")
        else:
            seen_ids.add(rl_id)
        if not _is_non_empty_str(desc):
            errors.append(f"{loc}.{KEY_DESCRIPTION}: must be a non-empty string")
        if isinstance(rl_id, str) and _is_non_empty_str(desc):
            normalized.append({KEY_ID: rl_id, KEY_DESCRIPTION: desc.strip()})
    return normalized, errors


def _validate_str_or_str_list(value: Any, loc: str, allowed: frozenset[str] | None = None) -> list[str]:
    errors: list[str] = []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        items = value
    else:
        return [f"{loc}: must be a non-empty string or non-empty list of strings"]
    for item in items:
        if not item.strip():
            errors.append(f"{loc}: entries must be non-empty strings")
        elif allowed is not None and item not in allowed:
            errors.append(f"{loc}: invalid value '{item}' (allowed: {sorted(allowed)})")
    return errors


def _validate_triggers(triggers: Any, errors: list[str]) -> dict[str, Any]:
    if not isinstance(triggers, dict):
        errors.append(f"{KEY_TRIGGERS}: must be a mapping")
        return {TRIGGER_CHAT: False, KEY_EVENTS: [], TRIGGER_PR: False}
    unknown = sorted(set(triggers.keys()) - ALLOWED_TRIGGER_KEYS)
    if unknown:
        errors.append(f"{KEY_TRIGGERS}: unknown keys {unknown}")
    out: dict[str, Any] = {TRIGGER_CHAT: False, KEY_EVENTS: [], TRIGGER_PR: False}
    if TRIGGER_CHAT in triggers:
        if not isinstance(triggers[TRIGGER_CHAT], bool):
            errors.append(f"{KEY_TRIGGERS}.{TRIGGER_CHAT}: must be a boolean")
        else:
            out[TRIGGER_CHAT] = triggers[TRIGGER_CHAT]
    if TRIGGER_PR in triggers:
        pr_val = triggers[TRIGGER_PR]
        if isinstance(pr_val, bool):
            out[TRIGGER_PR] = pr_val
        elif isinstance(pr_val, dict):
            pr_unknown = sorted(set(pr_val.keys()) - ALLOWED_PR_TRIGGER_KEYS)
            if pr_unknown:
                errors.append(f"{KEY_TRIGGERS}.{TRIGGER_PR}: unknown keys {pr_unknown}")
            if not isinstance(pr_val.get(KEY_ENABLED), bool):
                errors.append(
                    f"{KEY_TRIGGERS}.{TRIGGER_PR}.{KEY_ENABLED}: must be a boolean"
                )
            else:
                pr_out: dict[str, Any] = {KEY_ENABLED: pr_val[KEY_ENABLED]}
                if KEY_PATHS in pr_val and pr_val[KEY_PATHS] is not None:
                    raw_paths = pr_val[KEY_PATHS]
                    if not isinstance(raw_paths, list) or not all(
                        _is_non_empty_str(item) for item in raw_paths
                    ):
                        errors.append(
                            f"{KEY_TRIGGERS}.{TRIGGER_PR}.{KEY_PATHS}: "
                            "must be a list of non-empty strings"
                        )
                    else:
                        pr_out[KEY_PATHS] = [item.strip() for item in raw_paths]
                out[TRIGGER_PR] = pr_out
        else:
            errors.append(
                f"{KEY_TRIGGERS}.{TRIGGER_PR}: must be a boolean or mapping with boolean '{KEY_ENABLED}'"
            )
    if TRIGGER_SCHEDULE in triggers and triggers[TRIGGER_SCHEDULE] is not None:
        sched = triggers[TRIGGER_SCHEDULE]
        if not isinstance(sched, dict):
            errors.append(f"{KEY_TRIGGERS}.{TRIGGER_SCHEDULE}: must be a mapping")
        else:
            s_unknown = sorted(set(sched.keys()) - ALLOWED_SCHEDULE_KEYS)
            if s_unknown:
                errors.append(f"{KEY_TRIGGERS}.{TRIGGER_SCHEDULE}: unknown keys {s_unknown}")
            sched_out: dict[str, Any] = {}
            if KEY_CRON in sched and sched[KEY_CRON] is not None:
                cron_err = validate_cron_expression(sched[KEY_CRON])
                if cron_err is not None:
                    errors.append(f"{KEY_TRIGGERS}.{TRIGGER_SCHEDULE}.{KEY_CRON}: {cron_err}")
                else:
                    sched_out[KEY_CRON] = sched[KEY_CRON].strip()
            if KEY_ENABLED in sched:
                if not isinstance(sched[KEY_ENABLED], bool):
                    errors.append(
                        f"{KEY_TRIGGERS}.{TRIGGER_SCHEDULE}.{KEY_ENABLED}: must be a boolean"
                    )
                else:
                    sched_out[KEY_ENABLED] = sched[KEY_ENABLED]
            else:
                sched_out[KEY_ENABLED] = False
            if KEY_TIMEZONE in sched:
                if not _is_non_empty_str(sched[KEY_TIMEZONE]):
                    errors.append(
                        f"{KEY_TRIGGERS}.{TRIGGER_SCHEDULE}.{KEY_TIMEZONE}: must be a non-empty string"
                    )
                else:
                    sched_out[KEY_TIMEZONE] = sched[KEY_TIMEZONE].strip()
            out[TRIGGER_SCHEDULE] = sched_out
    if KEY_EVENTS in triggers:
        events = triggers[KEY_EVENTS]
        if not isinstance(events, list):
            errors.append(f"{KEY_TRIGGERS}.{KEY_EVENTS}: must be a list")
        else:
            norm_events: list[dict[str, Any]] = []
            for idx, rule in enumerate(events):
                loc = f"{KEY_TRIGGERS}.{KEY_EVENTS}[{idx}]"
                if not isinstance(rule, dict):
                    errors.append(f"{loc}: must be a mapping")
                    continue
                r_unknown = sorted(set(rule.keys()) - ALLOWED_EVENT_RULE_KEYS)
                if r_unknown:
                    errors.append(f"{loc}: unknown keys {r_unknown}")
                ev_kind = rule.get(KEY_KIND)
                if not isinstance(ev_kind, str) or ev_kind not in VALID_EVENT_RULE_KINDS:
                    errors.append(
                        f"{loc}.{KEY_KIND}: must be one of {sorted(VALID_EVENT_RULE_KINDS)}"
                    )
                if KEY_REASON in rule and not _is_non_empty_str(rule[KEY_REASON]):
                    errors.append(f"{loc}.{KEY_REASON}: must be a non-empty string")
                if KEY_REASONS in rule:
                    reasons = rule[KEY_REASONS]
                    if not isinstance(reasons, list) or not reasons or not all(
                        _is_non_empty_str(item) for item in reasons
                    ):
                        errors.append(
                            f"{loc}.{KEY_REASONS}: must be a non-empty list of non-empty strings"
                        )
                if KEY_REASON in rule and KEY_REASONS in rule:
                    errors.append(f"{loc}: specify either '{KEY_REASON}' or '{KEY_REASONS}', not both")
                if KEY_REASON_REGEX in rule:
                    pat = rule[KEY_REASON_REGEX]
                    if not _is_non_empty_str(pat):
                        errors.append(f"{loc}.{KEY_REASON_REGEX}: must be a non-empty string regex")
                    else:
                        try:
                            re.compile(pat)
                        except re.error as exc:
                            errors.append(f"{loc}.{KEY_REASON_REGEX}: invalid regex ({exc})")
                if KEY_SEVERITY_MIN in rule and rule[KEY_SEVERITY_MIN] not in VALID_SEVERITIES:
                    errors.append(
                        f"{loc}.{KEY_SEVERITY_MIN}: must be one of {sorted(VALID_SEVERITIES)}"
                    )
                if KEY_SOURCE in rule:
                    errors.extend(_validate_str_or_str_list(rule[KEY_SOURCE], f"{loc}.{KEY_SOURCE}"))
                if KEY_STATE in rule:
                    errors.extend(
                        _validate_str_or_str_list(
                            rule[KEY_STATE], f"{loc}.{KEY_STATE}", VALID_SIGNAL_STATES
                        )
                    )
                if KEY_ADAPTER in rule:
                    errors.extend(
                        _validate_str_or_str_list(rule[KEY_ADAPTER], f"{loc}.{KEY_ADAPTER}")
                    )
                if KEY_LABELS in rule:
                    labels = rule[KEY_LABELS]
                    if not isinstance(labels, dict) or not all(
                        _is_non_empty_str(k) and isinstance(v, (str, int, float, bool))
                        for k, v in labels.items()
                    ):
                        errors.append(
                            f"{loc}.{KEY_LABELS}: must be a mapping of string keys to scalar values"
                        )
                if KEY_LABEL_ANY in rule:
                    label_any = rule[KEY_LABEL_ANY]
                    valid_label_any = isinstance(label_any, dict) and bool(label_any)
                    if valid_label_any:
                        for k, v in label_any.items():
                            if not _is_non_empty_str(k):
                                valid_label_any = False
                                break
                            if isinstance(v, list):
                                if not v or not all(
                                    isinstance(item, (str, int, float, bool)) for item in v
                                ):
                                    valid_label_any = False
                                    break
                            elif not isinstance(v, (str, int, float, bool)):
                                valid_label_any = False
                                break
                    if not valid_label_any:
                        errors.append(
                            f"{loc}.{KEY_LABEL_ANY}: must be a non-empty mapping of string keys "
                            "to scalar values or non-empty lists of scalars"
                        )
                if KEY_NAMESPACES in rule and rule[KEY_NAMESPACES] is not None:
                    raw_namespaces = rule[KEY_NAMESPACES]
                    if not isinstance(raw_namespaces, list) or not all(
                        _is_non_empty_str(item) for item in raw_namespaces
                    ):
                        errors.append(
                            f"{loc}.{KEY_NAMESPACES}: must be a list of non-empty strings"
                        )
                elif KEY_NAMESPACES in rule and rule[KEY_NAMESPACES] is None:
                    errors.append(f"{loc}.{KEY_NAMESPACES}: must be a list of non-empty strings")
                norm_rule = copy.deepcopy(rule)
                if isinstance(norm_rule.get(KEY_NAMESPACES), list) and all(
                    isinstance(item, str) for item in norm_rule[KEY_NAMESPACES]
                ):
                    norm_rule[KEY_NAMESPACES] = [item.strip() for item in norm_rule[KEY_NAMESPACES]]
                norm_events.append(norm_rule)
            out[KEY_EVENTS] = norm_events
    return out


def validate_criteria_bounds(bounds: Any, errors: list[str]) -> dict[str, dict[str, Any]]:
    """Validate optional `criteria_bounds` mapping."""
    if not isinstance(bounds, dict):
        errors.append(f"{KEY_CRITERIA_BOUNDS}: must be a mapping")
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, spec in bounds.items():
        loc = f"{KEY_CRITERIA_BOUNDS}.{key}"
        if not _is_non_empty_str(key):
            errors.append(f"{KEY_CRITERIA_BOUNDS}: keys must be non-empty strings")
            continue
        if not isinstance(spec, dict):
            errors.append(f"{loc}: must be a mapping")
            continue
        unknown = sorted(set(spec.keys()) - ALLOWED_BOUND_KEYS)
        if unknown:
            errors.append(f"{loc}: unknown keys {unknown}")
        if KEY_BOUND_TYPE in spec and spec[KEY_BOUND_TYPE] not in VALID_BOUND_TYPES:
            errors.append(
                f"{loc}.{KEY_BOUND_TYPE}: must be one of {sorted(VALID_BOUND_TYPES)}"
            )
        if KEY_BOUND_MIN in spec and not is_strict_number(spec[KEY_BOUND_MIN]):
            errors.append(f"{loc}.{KEY_BOUND_MIN}: must be a finite number")
        if KEY_BOUND_MAX in spec and not is_strict_number(spec[KEY_BOUND_MAX]):
            errors.append(f"{loc}.{KEY_BOUND_MAX}: must be a finite number")
        if (
            KEY_BOUND_MIN in spec
            and KEY_BOUND_MAX in spec
            and is_strict_number(spec[KEY_BOUND_MIN])
            and is_strict_number(spec[KEY_BOUND_MAX])
            and spec[KEY_BOUND_MIN] > spec[KEY_BOUND_MAX]
        ):
            errors.append(f"{loc}: '{KEY_BOUND_MIN}' must be <= '{KEY_BOUND_MAX}'")
        if KEY_BOUND_ENUM in spec and (
            not isinstance(spec[KEY_BOUND_ENUM], list) or not spec[KEY_BOUND_ENUM]
        ):
            errors.append(f"{loc}.{KEY_BOUND_ENUM}: must be a non-empty list")
        if KEY_BOUND_LOCKED in spec and not isinstance(spec[KEY_BOUND_LOCKED], bool):
            errors.append(f"{loc}.{KEY_BOUND_LOCKED}: must be a boolean")
        if KEY_BOUND_MIN_ITEMS in spec and (
            not is_strict_int(spec[KEY_BOUND_MIN_ITEMS]) or spec[KEY_BOUND_MIN_ITEMS] < 0
        ):
            errors.append(f"{loc}.{KEY_BOUND_MIN_ITEMS}: must be a non-negative integer")
        if KEY_BOUND_MAX_ITEMS in spec and (
            not is_strict_int(spec[KEY_BOUND_MAX_ITEMS]) or spec[KEY_BOUND_MAX_ITEMS] < 0
        ):
            errors.append(f"{loc}.{KEY_BOUND_MAX_ITEMS}: must be a non-negative integer")
        if (
            KEY_BOUND_MIN_ITEMS in spec
            and KEY_BOUND_MAX_ITEMS in spec
            and is_strict_int(spec[KEY_BOUND_MIN_ITEMS])
            and is_strict_int(spec[KEY_BOUND_MAX_ITEMS])
            and spec[KEY_BOUND_MIN_ITEMS] > spec[KEY_BOUND_MAX_ITEMS]
        ):
            errors.append(f"{loc}: '{KEY_BOUND_MIN_ITEMS}' must be <= '{KEY_BOUND_MAX_ITEMS}'")
        if KEY_BOUND_PATTERN in spec:
            pat = spec[KEY_BOUND_PATTERN]
            if not isinstance(pat, str):
                errors.append(f"{loc}.{KEY_BOUND_PATTERN}: must be a string regex")
            else:
                try:
                    re.compile(pat)
                except re.error as exc:
                    errors.append(f"{loc}.{KEY_BOUND_PATTERN}: invalid regex ({exc})")
        out[key] = copy.deepcopy(spec)
    return out


def _validate_scope(scope: Any, errors: list[str]) -> dict[str, Any]:
    default_scope: dict[str, Any] = {KEY_DEFAULT: SCOPE_DEFAULT_FLEET, KEY_ALLOW_OVERRIDE: True}
    if scope is None:
        return default_scope
    if not isinstance(scope, dict):
        errors.append(f"{KEY_SCOPE}: must be a mapping")
        return default_scope
    unknown = sorted(set(scope.keys()) - ALLOWED_SCOPE_KEYS)
    if unknown:
        errors.append(f"{KEY_SCOPE}: unknown keys {unknown}")
    out = dict(default_scope)
    if KEY_DEFAULT in scope:
        if scope[KEY_DEFAULT] not in VALID_SCOPE_DEFAULTS:
            errors.append(
                f"{KEY_SCOPE}.{KEY_DEFAULT}: must be one of {sorted(VALID_SCOPE_DEFAULTS)}"
            )
        else:
            out[KEY_DEFAULT] = scope[KEY_DEFAULT]
    if KEY_ALLOW_OVERRIDE in scope:
        if not isinstance(scope[KEY_ALLOW_OVERRIDE], bool):
            errors.append(f"{KEY_SCOPE}.{KEY_ALLOW_OVERRIDE}: must be a boolean")
        else:
            out[KEY_ALLOW_OVERRIDE] = scope[KEY_ALLOW_OVERRIDE]
    return out


def _validate_verification(verification: Any, errors: list[str]) -> dict[str, Any]:
    default_ver: dict[str, Any] = {
        KEY_MODE: VERIFICATION_MODE_ADVISORY,
        KEY_REQUIRE_RECEIPTS: True,
        KEY_INVARIANTS: [],
    }
    if verification is None:
        return default_ver
    if not isinstance(verification, dict):
        errors.append(f"{KEY_VERIFICATION}: must be a mapping")
        return default_ver
    unknown = sorted(set(verification.keys()) - ALLOWED_VERIFICATION_KEYS)
    if unknown:
        errors.append(f"{KEY_VERIFICATION}: unknown keys {unknown}")
    out = copy.deepcopy(default_ver)
    if KEY_MODE in verification:
        if verification[KEY_MODE] not in VALID_VERIFICATION_MODES:
            errors.append(
                f"{KEY_VERIFICATION}.{KEY_MODE}: must be one of {sorted(VALID_VERIFICATION_MODES)}"
            )
        else:
            out[KEY_MODE] = verification[KEY_MODE]
    if KEY_REQUIRE_RECEIPTS in verification:
        if not isinstance(verification[KEY_REQUIRE_RECEIPTS], bool):
            errors.append(f"{KEY_VERIFICATION}.{KEY_REQUIRE_RECEIPTS}: must be a boolean")
        else:
            out[KEY_REQUIRE_RECEIPTS] = verification[KEY_REQUIRE_RECEIPTS]
    if KEY_INVARIANTS in verification:
        if not isinstance(verification[KEY_INVARIANTS], list):
            errors.append(f"{KEY_VERIFICATION}.{KEY_INVARIANTS}: must be a list")
        else:
            out[KEY_INVARIANTS] = copy.deepcopy(verification[KEY_INVARIANTS])
    return out


def validate_delivery(delivery: Any, errors: list[str]) -> dict[str, Any]:
    """Validate optional `delivery` fan-out, batching, and wave configuration."""
    if not isinstance(delivery, dict):
        errors.append(f"{KEY_DELIVERY}: must be a mapping")
        return {}
    unknown = sorted(set(delivery.keys()) - ALLOWED_DELIVERY_KEYS)
    if unknown:
        errors.append(f"{KEY_DELIVERY}: unknown keys {unknown}")
    out: dict[str, Any] = {}
    enum_checks: tuple[tuple[str, frozenset[str]], ...] = (
        (KEY_MODE, VALID_DELIVERY_MODES),
        (KEY_GROUP_BY, VALID_DELIVERY_GROUP_BY),
        (KEY_TARGET_REPO, VALID_DELIVERY_TARGET_REPO),
        (KEY_SHARD_BY, VALID_DELIVERY_SHARD_BY),
    )
    for key, allowed in enum_checks:
        if key in delivery:
            val = delivery[key]
            if val not in allowed:
                errors.append(f"{KEY_DELIVERY}.{key}: must be one of {sorted(allowed)}")
            else:
                out[key] = val
    for cap_key in (*DELIVERY_CAP_KEYS, KEY_COOLDOWN_HOURS):
        if cap_key in delivery:
            val = delivery[cap_key]
            min_allowed = 1 if cap_key == KEY_MAX_CLUSTERS_PER_PR else 0
            if not is_strict_int(val) or val < min_allowed:
                if min_allowed == 1:
                    errors.append(f"{KEY_DELIVERY}.{cap_key}: must be an integer >= 1")
                else:
                    errors.append(f"{KEY_DELIVERY}.{cap_key}: must be a non-negative integer")
            else:
                out[cap_key] = val
    if KEY_WAVES in delivery:
        raw_waves = delivery[KEY_WAVES]
        if (
            not isinstance(raw_waves, list)
            or not raw_waves
            or not all(is_strict_int(item) and item >= 1 for item in raw_waves)
        ):
            errors.append(f"{KEY_DELIVERY}.{KEY_WAVES}: must be a non-empty list of integers >= 1")
        else:
            out[KEY_WAVES] = list(raw_waves)
    return out


def validate_skill_exists(skill_name: str, skills_dir: Path) -> str | None:
    """Return an error string if `<skills_dir>/<skill_name>/SKILL.md` is missing or unsafe."""
    if not NAME_RE.fullmatch(skill_name):
        return f"{KEY_SKILL}: '{skill_name}' is not a valid skill name"
    try:
        skill_file = resolve_confined_path(
            skills_dir, f"{skill_name}/{SKILL_FILENAME}", KEY_SKILL
        )
    except SchemaValidationError as exc:
        return str(exc)
    if not skill_file.is_file():
        return f"{KEY_SKILL}: '{skill_name}' not found under '{skills_dir}'"
    return None


def validate_capability_manifest(
    raw: Any,
    *,
    expected_name: str | None = None,
    skills_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate and normalize a standalone `kube-agents.capability/v1` manifest."""
    if not isinstance(raw, dict):
        raise SchemaValidationError("capability manifest must be a YAML mapping")

    forbidden = sorted(set(raw.keys()) & FORBIDDEN_OVERRIDE_KEYS)
    if forbidden:
        raise PolicyViolationError(
            f"capability manifest contains forbidden key(s): {forbidden}"
        )

    errors: list[str] = []
    missing = sorted(REQUIRED_CAPABILITY_KEYS - set(raw.keys()))
    if missing:
        errors.append(f"missing required key(s): {missing}")
    unknown = sorted(set(raw.keys()) - ALLOWED_CAPABILITY_KEYS)
    if unknown:
        errors.append(f"unknown top-level key(s): {unknown}")

    if raw.get(KEY_SCHEMA) != CAPABILITY_SCHEMA:
        errors.append(
            f"{KEY_SCHEMA}: expected '{CAPABILITY_SCHEMA}', got {raw.get(KEY_SCHEMA)!r}"
        )
    name = raw.get(KEY_NAME)
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        errors.append(f"{KEY_NAME}: must match {NAME_RE.pattern}")
    elif expected_name is not None and name != expected_name:
        errors.append(
            f"{KEY_NAME}: '{name}' does not match directory name '{expected_name}'"
        )
    version = raw.get(KEY_VERSION)
    if not is_strict_int(version) or version < MIN_PACK_VERSION:
        errors.append(f"{KEY_VERSION}: must be an integer >= {MIN_PACK_VERSION}")
    kind = raw.get(KEY_KIND)
    if kind not in VALID_KINDS:
        errors.append(f"{KEY_KIND}: must be one of {sorted(VALID_KINDS)}")
    if not _is_non_empty_str(raw.get(KEY_TITLE)):
        errors.append(f"{KEY_TITLE}: must be a non-empty string")
    if not _is_non_empty_str(raw.get(KEY_DESCRIPTION)):
        errors.append(f"{KEY_DESCRIPTION}: must be a non-empty string")
    skill = raw.get(KEY_SKILL)
    if not isinstance(skill, str) or not NAME_RE.fullmatch(skill):
        errors.append(f"{KEY_SKILL}: must match {NAME_RE.pattern}")
    elif skills_dir is not None:
        skill_err = validate_skill_exists(skill, skills_dir)
        if skill_err is not None:
            errors.append(skill_err)

    risk_tier = raw.get(KEY_RISK_TIER)
    if risk_tier not in VALID_RISK_TIERS:
        errors.append(f"{KEY_RISK_TIER}: must be one of {sorted(VALID_RISK_TIERS)}")

    triggers = _validate_triggers(raw.get(KEY_TRIGGERS), errors)
    scope = _validate_scope(raw.get(KEY_SCOPE), errors)
    verification = _validate_verification(raw.get(KEY_VERIFICATION), errors)
    delivery: dict[str, Any] | None = None
    if KEY_DELIVERY in raw and raw[KEY_DELIVERY] is not None:
        delivery = validate_delivery(raw[KEY_DELIVERY], errors)

    references: list[str] = []
    if KEY_REFERENCES in raw and raw[KEY_REFERENCES] is not None:
        raw_refs = raw[KEY_REFERENCES]
        if not isinstance(raw_refs, list):
            errors.append(f"{KEY_REFERENCES}: must be a list of relative file paths")
        else:
            for idx, ref in enumerate(raw_refs):
                try:
                    references.append(workspace_paths.validate_path(ref))
                except workspace_paths.WorkspaceError as exc:
                    errors.append(f"{KEY_REFERENCES}[{idx}]: {exc}")

    criteria_val = raw.get(KEY_CRITERIA, {})
    if criteria_val is None:
        criteria_val = {}
    if not isinstance(criteria_val, dict):
        errors.append(f"{KEY_CRITERIA}: must be a mapping")
        criteria_val = {}
    else:
        bad_crit = sorted(set(criteria_val.keys()) & FORBIDDEN_CRITERIA_KEYS)
        if bad_crit:
            raise PolicyViolationError(
                f"{KEY_CRITERIA}: forbidden key(s) {bad_crit}"
            )

    bounds_val: dict[str, dict[str, Any]] = {}
    if KEY_CRITERIA_BOUNDS in raw and raw[KEY_CRITERIA_BOUNDS] is not None:
        bounds_val = validate_criteria_bounds(raw[KEY_CRITERIA_BOUNDS], errors)

    strict_flag = False
    for flag_key in (KEY_STRICT, KEY_CRITERIA_STRICT):
        if flag_key in raw:
            if not isinstance(raw[flag_key], bool):
                errors.append(f"{flag_key}: must be a boolean")
            else:
                strict_flag = strict_flag or raw[flag_key]

    red_lines, rl_errors = validate_red_lines_list(raw.get(KEY_RED_LINES), KEY_RED_LINES)
    errors.extend(rl_errors)

    if KEY_ADDITIONAL_RED_LINES in raw and raw[KEY_ADDITIONAL_RED_LINES] is not None:
        extra_rl, extra_errs = validate_red_lines_list(
            raw[KEY_ADDITIONAL_RED_LINES], KEY_ADDITIONAL_RED_LINES
        )
        errors.extend(extra_errs)
        existing_ids = {item[KEY_ID] for item in red_lines}
        for item in extra_rl:
            if item[KEY_ID] in existing_ids:
                errors.append(
                    f"{KEY_ADDITIONAL_RED_LINES}: duplicate red_line id '{item[KEY_ID]}'"
                )
            else:
                red_lines.append(item)
                existing_ids.add(item[KEY_ID])

    snapshot = raw.get(KEY_SNAPSHOT, "")
    if snapshot is None:
        snapshot = ""
    if not isinstance(snapshot, str):
        errors.append(f"{KEY_SNAPSHOT}: must be a string")

    tools_required: list[str] = []
    if KEY_TOOLS_REQUIRED in raw and raw[KEY_TOOLS_REQUIRED] is not None:
        raw_tools = raw[KEY_TOOLS_REQUIRED]
        if not isinstance(raw_tools, list) or not all(_is_non_empty_str(t) for t in raw_tools):
            errors.append(f"{KEY_TOOLS_REQUIRED}: must be a list of non-empty strings")
        else:
            tools_required = [t.strip() for t in raw_tools]

    metadata: dict[str, Any] = {}
    if KEY_METADATA in raw and raw[KEY_METADATA] is not None:
        if not isinstance(raw[KEY_METADATA], dict):
            errors.append(f"{KEY_METADATA}: must be a mapping")
        else:
            metadata = copy.deepcopy(raw[KEY_METADATA])

    if errors:
        raise SchemaValidationError("; ".join(errors), errors=errors)

    normalized: dict[str, Any] = {
        KEY_SCHEMA: CAPABILITY_SCHEMA,
        KEY_NAME: name,
        KEY_VERSION: version,
        KEY_KIND: kind,
        KEY_TITLE: raw[KEY_TITLE].strip(),
        KEY_DESCRIPTION: raw[KEY_DESCRIPTION].strip(),
        KEY_SKILL: skill,
        KEY_REFERENCES: references,
        KEY_TRIGGERS: triggers,
        KEY_SCOPE: scope,
        KEY_CRITERIA: normalize_for_json(copy.deepcopy(criteria_val)),
        KEY_CRITERIA_BOUNDS: bounds_val,
        KEY_STRICT: strict_flag,
        KEY_RED_LINES: red_lines,
        KEY_SNAPSHOT: snapshot.strip() if isinstance(snapshot, str) else "",
        KEY_VERIFICATION: verification,
        KEY_RISK_TIER: risk_tier,
        KEY_TOOLS_REQUIRED: tools_required,
        KEY_METADATA: normalize_for_json(metadata),
    }
    if delivery is not None:
        normalized[KEY_DELIVERY] = delivery
    return normalized
