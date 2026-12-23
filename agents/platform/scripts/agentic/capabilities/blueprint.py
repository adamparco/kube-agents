"""Declarative fleet blueprint and intent exception diff evaluation."""

from __future__ import annotations

import copy
import datetime
import fnmatch
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import workspace_paths

from . import schema

# Blueprint document keys.
KEY_DEFAULTS = "defaults"
KEY_COHORTS = "cohorts"
KEY_MATCH = "match"
KEY_SET = "set"
KEY_REQUIRED_FIELDS = "required_fields"

# Cohort match clause keys.
MATCH_ENV = "env"
MATCH_AUTOPILOT = "autopilot"
MATCH_REGION = "region"
MATCH_LABELS = "labels"
MATCH_NAME_GLOB = "name_glob"
ALLOWED_MATCH_KEYS = frozenset({
    MATCH_ENV,
    MATCH_AUTOPILOT,
    MATCH_REGION,
    MATCH_LABELS,
    MATCH_NAME_GLOB,
})
ALLOWED_BLUEPRINT_KEYS = frozenset({
    schema.KEY_SCHEMA,
    schema.KEY_VERSION,
    schema.KEY_NAME,
    schema.KEY_DESCRIPTION,
    KEY_DEFAULTS,
    KEY_COHORTS,
    KEY_REQUIRED_FIELDS,
})
REQUIRED_COHORT_KEYS = frozenset({schema.KEY_NAME, KEY_MATCH, KEY_SET})

# Intent document keys (compatible with `.kube-agents/intent.yaml` `paths:`).
KEY_PATHS = "paths"
KEY_EXCEPTIONS = "exceptions"
ALLOWED_INTENT_KEYS = frozenset({
    schema.KEY_SCHEMA,
    schema.KEY_VERSION,
    KEY_PATHS,
    KEY_EXCEPTIONS,
})

KEY_CLUSTERS = "clusters"
KEY_FIELD = "field"
KEY_VALUE = "value"
KEY_OWNER = "owner"
KEY_EXPIRES_AT = "expires_at"
REQUIRED_EXCEPTION_KEYS = frozenset({schema.KEY_ID, KEY_CLUSTERS, KEY_FIELD, schema.KEY_REASON})
ALLOWED_EXCEPTION_KEYS = REQUIRED_EXCEPTION_KEYS | frozenset({KEY_VALUE, KEY_OWNER, KEY_EXPIRES_AT})

# Fact lookup aliases aligned with GKE cluster JSON and `automation.yaml`.
FACT_NAME_KEYS = ("name", "cluster", "id")
FACT_LOCATION_KEY = "location"
FACT_LABELS_KEY = "labels"
FACT_RESOURCE_LABELS_KEY = "resourceLabels"
FACT_AUTOPILOT_ENABLED_PATH = "autopilot.enabled"
ENV_LABEL_PRECEDENCE = ("environment", "env", "stage", "tier")
GCP_ZONE_RE = re.compile(r"^((?:u-)?[a-z]+-[a-z0-9]+)-[a-z]\Z")

SOURCE_DEFAULTS = "defaults"
END_OF_DAY_HOUR = 23
END_OF_DAY_MINUTE = 59
END_OF_DAY_SECOND = 59
DATE_ONLY_LEN = 10

# Diff output keys.
OUT_EVALUATED_AT = "evaluated_at"
OUT_CLUSTERS_EVALUATED = "clusters_evaluated"
OUT_SUMMARY = "summary"
OUT_COMPLIANT = "compliant"
OUT_DRIFTED = "drifted"
OUT_EXCEPTED = "excepted"
OUT_EXPIRED_EXCEPTIONS = "expired_exceptions"
OUT_UNEVALUATED = "unevaluated"
OUT_WARNINGS = "warnings"
OUT_MATCHED_COHORTS = "matched_cohorts"
OUT_EXPECTED = "expected"
OUT_ACTUAL = "actual"
OUT_COHORT = "cohort"
OUT_CLUSTER = "cluster"
OUT_EXCEPTION_ID = "exception_id"
OUT_EXPIRED_EXCEPTION_ID = "expired_exception_id"
OUT_WARNING = "warning"
OUT_REQUIRED = "required"
REASON_MISSING_REQUIRED = "required fact is missing"
INTERNAL_EXPIRES_DT = "_expires_at_dt"
INTERNAL_HAS_VALUE = "_has_value"
MAX_FACTS_FILE_BYTES = 64 * 1024 * 1024
ALLOWED_SUMMARIZE_GROUP_BY = frozenset({"", "field", "cohort", "region", "cluster"})
OUT_SUMMARIZED = "summarized"
OUT_ONLY_DRIFTED = "only_drifted"
OUT_TRUNCATED = "truncated"
OUT_LIMIT = "limit"
OUT_GROUP_BY = "group_by"
OUT_GROUPS = "grouped"


def parse_timestamp(raw: Any, label: str) -> datetime.datetime:
    """Parse an ISO-8601 date or datetime into an aware UTC datetime."""
    if isinstance(raw, datetime.datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=datetime.timezone.utc)
        return raw.astimezone(datetime.timezone.utc)
    if isinstance(raw, datetime.date):
        return datetime.datetime(
            raw.year,
            raw.month,
            raw.day,
            END_OF_DAY_HOUR,
            END_OF_DAY_MINUTE,
            END_OF_DAY_SECOND,
            tzinfo=datetime.timezone.utc,
        )
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise schema.SchemaValidationError(f"{label}: timestamp must not be empty")
        if text.endswith(schema.UTC_Z_SUFFIX):
            text = text[: -len(schema.UTC_Z_SUFFIX)] + schema.UTC_OFFSET_SUFFIX
        try:
            if len(text) == DATE_ONLY_LEN and "T" not in text and " " not in text:
                parsed_date = datetime.date.fromisoformat(text)
                return datetime.datetime(
                    parsed_date.year,
                    parsed_date.month,
                    parsed_date.day,
                    END_OF_DAY_HOUR,
                    END_OF_DAY_MINUTE,
                    END_OF_DAY_SECOND,
                    tzinfo=datetime.timezone.utc,
                )
            parsed_dt = datetime.datetime.fromisoformat(text)
        except ValueError as exc:
            raise schema.SchemaValidationError(
                f"{label}: invalid ISO-8601 timestamp {raw!r}"
            ) from exc
        if parsed_dt.tzinfo is None:
            return parsed_dt.replace(tzinfo=datetime.timezone.utc)
        return parsed_dt.astimezone(datetime.timezone.utc)
    raise schema.SchemaValidationError(f"{label}: expected ISO-8601 date or datetime")


def validate_blueprint_data(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Validate and normalize a blueprint mapping, returning `(normalized, errors)`."""
    errors: list[str] = []
    if not isinstance(raw, dict):
        return {}, ["blueprint must be a YAML mapping"]
    unknown = sorted(set(raw.keys()) - ALLOWED_BLUEPRINT_KEYS)
    if unknown:
        errors.append(f"blueprint: unknown top-level key(s): {unknown}")
    if schema.KEY_SCHEMA in raw and raw[schema.KEY_SCHEMA] != schema.BLUEPRINT_SCHEMA:
        errors.append(
            f"blueprint.{schema.KEY_SCHEMA}: expected '{schema.BLUEPRINT_SCHEMA}', "
            f"got {raw[schema.KEY_SCHEMA]!r}"
        )
    if schema.KEY_VERSION in raw and (
        not schema.is_strict_int(raw[schema.KEY_VERSION])
        or raw[schema.KEY_VERSION] < schema.MIN_PACK_VERSION
    ):
        errors.append(
            f"blueprint.{schema.KEY_VERSION}: must be an integer >= {schema.MIN_PACK_VERSION}"
        )

    defaults = raw.get(KEY_DEFAULTS, {})
    if defaults is None:
        defaults = {}
    if not isinstance(defaults, dict):
        errors.append(f"blueprint.{KEY_DEFAULTS}: must be a mapping")
        defaults = {}

    required_fields_raw = raw.get(KEY_REQUIRED_FIELDS, [])
    if required_fields_raw is None:
        required_fields_raw = []
    required_fields: list[str] = []
    if not isinstance(required_fields_raw, list) or not all(
        isinstance(item, str) and item.strip() for item in required_fields_raw
    ):
        errors.append(f"blueprint.{KEY_REQUIRED_FIELDS}: must be a list of non-empty strings")
    else:
        required_fields = [item.strip() for item in required_fields_raw]

    cohorts_raw = raw.get(KEY_COHORTS, [])
    if cohorts_raw is None:
        cohorts_raw = []
    cohorts: list[dict[str, Any]] = []
    if not isinstance(cohorts_raw, list):
        errors.append(f"blueprint.{KEY_COHORTS}: must be a list")
    else:
        seen_names: set[str] = set()
        for idx, cohort in enumerate(cohorts_raw):
            loc = f"blueprint.{KEY_COHORTS}[{idx}]"
            if not isinstance(cohort, dict):
                errors.append(f"{loc}: must be a mapping")
                continue
            missing = sorted(REQUIRED_COHORT_KEYS - set(cohort.keys()))
            if missing:
                errors.append(f"{loc}: missing required key(s): {missing}")
                continue
            c_unknown = sorted(set(cohort.keys()) - REQUIRED_COHORT_KEYS)
            if c_unknown:
                errors.append(f"{loc}: unknown key(s): {c_unknown}")
            c_name = cohort.get(schema.KEY_NAME)
            if not isinstance(c_name, str) or not c_name.strip():
                errors.append(f"{loc}.{schema.KEY_NAME}: must be a non-empty string")
            elif c_name in seen_names:
                errors.append(f"{loc}.{schema.KEY_NAME}: duplicate cohort '{c_name}'")
            else:
                seen_names.add(c_name)
            match_val = cohort.get(KEY_MATCH)
            if not isinstance(match_val, dict):
                errors.append(f"{loc}.{KEY_MATCH}: must be a mapping")
                continue
            m_unknown = sorted(set(match_val.keys()) - ALLOWED_MATCH_KEYS)
            if m_unknown:
                errors.append(f"{loc}.{KEY_MATCH}: unknown key(s): {m_unknown}")
            if MATCH_AUTOPILOT in match_val and not isinstance(match_val[MATCH_AUTOPILOT], bool):
                errors.append(f"{loc}.{KEY_MATCH}.{MATCH_AUTOPILOT}: must be a boolean")
            for str_clause in (MATCH_ENV, MATCH_REGION, MATCH_NAME_GLOB):
                if str_clause in match_val:
                    clause_val = match_val[str_clause]
                    valid_str = isinstance(clause_val, str) and bool(clause_val.strip())
                    valid_list = (
                        isinstance(clause_val, list)
                        and bool(clause_val)
                        and all(isinstance(v, str) and v.strip() for v in clause_val)
                    )
                    if not (valid_str or valid_list):
                        errors.append(
                            f"{loc}.{KEY_MATCH}.{str_clause}: must be a non-empty string or list of strings"
                        )
            if MATCH_LABELS in match_val:
                labels_val = match_val[MATCH_LABELS]
                if not isinstance(labels_val, dict) or not all(
                    isinstance(k, str) and k.strip() and isinstance(v, (str, int, float, bool))
                    for k, v in labels_val.items()
                ):
                    errors.append(
                        f"{loc}.{KEY_MATCH}.{MATCH_LABELS}: must be a mapping of string keys to scalar values"
                    )
            set_val = cohort.get(KEY_SET)
            if not isinstance(set_val, dict):
                errors.append(f"{loc}.{KEY_SET}: must be a mapping")
                continue
            cohorts.append({
                schema.KEY_NAME: str(c_name).strip(),
                KEY_MATCH: copy.deepcopy(match_val),
                KEY_SET: schema.normalize_for_json(copy.deepcopy(set_val)),
            })

    normalized = {
        schema.KEY_SCHEMA: schema.BLUEPRINT_SCHEMA,
        KEY_DEFAULTS: schema.normalize_for_json(copy.deepcopy(defaults)),
        KEY_COHORTS: cohorts,
        KEY_REQUIRED_FIELDS: required_fields,
    }
    return normalized, errors


def load_blueprint(path: Path, *, root: Path | None = None) -> dict[str, Any]:
    """Load and validate a `blueprint.yaml` file."""
    raw = schema.load_yaml_mapping(path, root=root)
    normalized, errors = validate_blueprint_data(raw)
    if errors:
        raise schema.SchemaValidationError(f"{path}: " + "; ".join(errors), errors=errors)
    return normalized


def validate_intent_data(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Validate an `intent.yaml` file, preserving compatibility with `paths:`."""
    errors: list[str] = []
    if not isinstance(raw, dict):
        return {}, ["intent must be a YAML mapping"]
    unknown = sorted(set(raw.keys()) - ALLOWED_INTENT_KEYS)
    if unknown:
        errors.append(f"intent: unknown top-level key(s): {unknown}")

    paths: list[str] = []
    if KEY_PATHS in raw and raw[KEY_PATHS] is not None:
        raw_paths = raw[KEY_PATHS]
        if not isinstance(raw_paths, list):
            errors.append(f"intent.{KEY_PATHS}: must be a list of relative prefixes")
        else:
            for idx, entry in enumerate(raw_paths):
                if not isinstance(entry, str) or not entry.strip():
                    errors.append(f"intent.{KEY_PATHS}[{idx}]: must be a non-empty string")
                    continue
                trimmed = entry.rstrip("/")
                if not trimmed:
                    errors.append(f"intent.{KEY_PATHS}[{idx}]: must be a relative prefix")
                    continue
                try:
                    workspace_paths.validate_path(trimmed)
                except workspace_paths.WorkspaceError as exc:
                    errors.append(f"intent.{KEY_PATHS}[{idx}]: {exc}")
                else:
                    paths.append(entry)

    exceptions: list[dict[str, Any]] = []
    if KEY_EXCEPTIONS in raw and raw[KEY_EXCEPTIONS] is not None:
        raw_exc = raw[KEY_EXCEPTIONS]
        if not isinstance(raw_exc, list):
            errors.append(f"intent.{KEY_EXCEPTIONS}: must be a list")
        else:
            seen_ids: set[str] = set()
            for idx, item in enumerate(raw_exc):
                loc = f"intent.{KEY_EXCEPTIONS}[{idx}]"
                if not isinstance(item, dict):
                    errors.append(f"{loc}: must be a mapping")
                    continue
                missing = sorted(REQUIRED_EXCEPTION_KEYS - set(item.keys()))
                if missing:
                    errors.append(f"{loc}: missing required key(s): {missing}")
                    continue
                e_unknown = sorted(set(item.keys()) - ALLOWED_EXCEPTION_KEYS)
                if e_unknown:
                    errors.append(f"{loc}: unknown key(s): {e_unknown}")
                exc_id = item.get(schema.KEY_ID)
                if not isinstance(exc_id, str) or not exc_id.strip():
                    errors.append(f"{loc}.{schema.KEY_ID}: must be a non-empty string")
                elif exc_id in seen_ids:
                    errors.append(f"{loc}.{schema.KEY_ID}: duplicate exception id '{exc_id}'")
                else:
                    seen_ids.add(exc_id)
                clusters_raw = item.get(KEY_CLUSTERS)
                if isinstance(clusters_raw, str) and clusters_raw.strip():
                    clusters = [clusters_raw.strip()]
                elif (
                    isinstance(clusters_raw, list)
                    and clusters_raw
                    and all(isinstance(c, str) and c.strip() for c in clusters_raw)
                ):
                    clusters = [c.strip() for c in clusters_raw]
                else:
                    errors.append(
                        f"{loc}.{KEY_CLUSTERS}: must be a non-empty string or list of strings"
                    )
                    clusters = []
                field = item.get(KEY_FIELD)
                if not isinstance(field, str) or not field.strip():
                    errors.append(f"{loc}.{KEY_FIELD}: must be a non-empty string")
                reason = item.get(schema.KEY_REASON)
                if not isinstance(reason, str) or not reason.strip():
                    errors.append(f"{loc}.{schema.KEY_REASON}: must be a non-empty string")
                owner = item.get(KEY_OWNER, "")
                if owner is not None and not isinstance(owner, str):
                    errors.append(f"{loc}.{KEY_OWNER}: must be a string")
                    owner = ""
                expires_at_dt: datetime.datetime | None = None
                expires_at_iso: str | None = None
                if KEY_EXPIRES_AT in item and item[KEY_EXPIRES_AT] is not None:
                    try:
                        expires_at_dt = parse_timestamp(
                            item[KEY_EXPIRES_AT], f"{loc}.{KEY_EXPIRES_AT}"
                        )
                        expires_at_iso = schema.utc_now_iso(expires_at_dt)
                    except schema.SchemaValidationError as exc:
                        errors.append(str(exc))
                entry_out: dict[str, Any] = {
                    schema.KEY_ID: str(exc_id).strip() if isinstance(exc_id, str) else "",
                    KEY_CLUSTERS: clusters,
                    KEY_FIELD: str(field).strip() if isinstance(field, str) else "",
                    schema.KEY_REASON: str(reason).strip() if isinstance(reason, str) else "",
                    KEY_OWNER: owner.strip() if isinstance(owner, str) else "",
                    KEY_EXPIRES_AT: expires_at_iso,
                    INTERNAL_EXPIRES_DT: expires_at_dt,
                    INTERNAL_HAS_VALUE: KEY_VALUE in item,
                }
                if KEY_VALUE in item:
                    entry_out[KEY_VALUE] = schema.normalize_for_json(copy.deepcopy(item[KEY_VALUE]))
                exceptions.append(entry_out)

    return {KEY_PATHS: paths, KEY_EXCEPTIONS: exceptions}, errors


def load_intent(path: Path, *, root: Path | None = None) -> dict[str, Any]:
    """Load and validate an `intent.yaml` file."""
    raw = schema.load_yaml_mapping(path, root=root)
    normalized, errors = validate_intent_data(raw)
    if errors:
        raise schema.SchemaValidationError(f"{path}: " + "; ".join(errors), errors=errors)
    return normalized


def get_fact_value(facts: Mapping[str, Any], dot_path: str) -> tuple[bool, Any]:
    """Look up a dot-path in a flat or nested cluster fact mapping."""
    if dot_path in facts:
        return True, facts[dot_path]
    current: Any = facts
    for segment in dot_path.split(schema.DOT_SEP):
        if not isinstance(current, Mapping) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def _extract_labels(facts: Mapping[str, Any]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for key in (FACT_RESOURCE_LABELS_KEY, FACT_LABELS_KEY):
        raw = facts.get(key)
        if isinstance(raw, Mapping):
            for k, v in raw.items():
                if v is not None:
                    merged[str(k)] = str(v)
    return merged


def _extract_env(facts: Mapping[str, Any], labels: Mapping[str, str]) -> str:
    found, direct = get_fact_value(facts, MATCH_ENV)
    if found and isinstance(direct, str) and direct.strip():
        return direct.strip()
    for label_key in ENV_LABEL_PRECEDENCE:
        val = labels.get(label_key)
        if val:
            return val.strip()
    return ""


def _extract_autopilot(facts: Mapping[str, Any]) -> bool | None:
    found, nested = get_fact_value(facts, FACT_AUTOPILOT_ENABLED_PATH)
    if found and isinstance(nested, bool):
        return nested
    raw = facts.get(MATCH_AUTOPILOT)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, Mapping) and isinstance(raw.get(schema.KEY_ENABLED), bool):
        return raw[schema.KEY_ENABLED]
    return None


def _extract_region_candidates(facts: Mapping[str, Any]) -> set[str]:
    candidates: set[str] = set()
    for key in (MATCH_REGION, FACT_LOCATION_KEY):
        found, val = get_fact_value(facts, key)
        if found and isinstance(val, str) and val.strip():
            trimmed = val.strip()
            candidates.add(trimmed)
            zone_match = GCP_ZONE_RE.match(trimmed)
            if zone_match is not None:
                candidates.add(zone_match.group(1))
    return candidates


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]


def _cohort_matches(
    cluster_name: str,
    facts: Mapping[str, Any],
    match_spec: Mapping[str, Any],
) -> bool:
    labels = _extract_labels(facts)
    if MATCH_ENV in match_spec:
        env = _extract_env(facts, labels)
        if env not in _as_str_list(match_spec[MATCH_ENV]):
            return False
    if MATCH_AUTOPILOT in match_spec:
        expected_ap = bool(match_spec[MATCH_AUTOPILOT])
        actual_ap = _extract_autopilot(facts)
        # GKE Standard clusters frequently omit `autopilot.enabled`; treat None as False only
        # when checking `autopilot: false` on a dict that includes standard cluster identity.
        resolved_ap = False if actual_ap is None else actual_ap
        if resolved_ap != expected_ap:
            return False
    if MATCH_REGION in match_spec:
        regions = _extract_region_candidates(facts)
        wanted = set(_as_str_list(match_spec[MATCH_REGION]))
        if not (regions & wanted):
            return False
    if MATCH_LABELS in match_spec:
        for k, v in match_spec[MATCH_LABELS].items():
            if labels.get(str(k)) != str(v):
                return False
    if MATCH_NAME_GLOB in match_spec:
        patterns = _as_str_list(match_spec[MATCH_NAME_GLOB])
        if not any(fnmatch.fnmatchcase(cluster_name, pat) for pat in patterns):
            return False
    return True


def _normalize_facts_input(raw_facts: Any) -> list[tuple[str, Mapping[str, Any]]]:
    if isinstance(raw_facts, Mapping) and KEY_CLUSTERS in raw_facts and isinstance(
        raw_facts[KEY_CLUSTERS], list
    ):
        raw_facts = raw_facts[KEY_CLUSTERS]
    if isinstance(raw_facts, list):
        items: list[tuple[str, Mapping[str, Any]]] = []
        for idx, entry in enumerate(raw_facts):
            if not isinstance(entry, Mapping):
                raise schema.SchemaValidationError(
                    f"facts[{idx}]: expected a cluster fact object"
                )
            cluster_name = ""
            for key in FACT_NAME_KEYS:
                candidate = entry.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    cluster_name = candidate.strip()
                    break
            if not cluster_name:
                raise schema.SchemaValidationError(
                    f"facts[{idx}]: missing cluster name (expected one of {FACT_NAME_KEYS})"
                )
            items.append((cluster_name, entry))
        return items
    if isinstance(raw_facts, Mapping):
        items = []
        for name, entry in sorted(raw_facts.items(), key=lambda pair: str(pair[0])):
            if not isinstance(entry, Mapping):
                raise schema.SchemaValidationError(
                    f"facts.{name}: expected a cluster fact object"
                )
            items.append((str(name), entry))
        return items
    raise schema.SchemaValidationError(
        "facts must be a JSON list of cluster objects or a mapping of cluster name to facts"
    )


def _exception_applies_to_cluster(exc: Mapping[str, Any], cluster_name: str) -> bool:
    return any(fnmatch.fnmatchcase(cluster_name, pat) for pat in exc[KEY_CLUSTERS])


def _compile_glob_patterns(patterns: list[str] | tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(fnmatch.translate(pat)) for pat in patterns)


def _compile_cohort_match(match_spec: Mapping[str, Any]) -> tuple[
    frozenset[str] | None,
    bool | None,
    frozenset[str] | None,
    tuple[tuple[str, str], ...] | None,
    tuple[re.Pattern[str], ...] | None,
]:
    env_set = frozenset(_as_str_list(match_spec[MATCH_ENV])) if MATCH_ENV in match_spec else None
    autopilot_val = bool(match_spec[MATCH_AUTOPILOT]) if MATCH_AUTOPILOT in match_spec else None
    region_set = frozenset(_as_str_list(match_spec[MATCH_REGION])) if MATCH_REGION in match_spec else None
    label_items = (
        tuple((str(k), str(v)) for k, v in match_spec[MATCH_LABELS].items())
        if MATCH_LABELS in match_spec
        else None
    )
    name_regexes = (
        _compile_glob_patterns(_as_str_list(match_spec[MATCH_NAME_GLOB]))
        if MATCH_NAME_GLOB in match_spec
        else None
    )
    return env_set, autopilot_val, region_set, label_items, name_regexes


def _normalize_scalar_or_json(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return schema.normalize_for_json(value)


def diff_blueprint(
    blueprint: Mapping[str, Any],
    raw_facts: Any,
    *,
    intent: Mapping[str, Any] | None = None,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Evaluate cluster facts against a declarative blueprint and intent exceptions."""
    evaluated_now = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if evaluated_now.tzinfo is None:
        evaluated_now = evaluated_now.replace(tzinfo=datetime.timezone.utc)
    else:
        evaluated_now = evaluated_now.astimezone(datetime.timezone.utc)

    defaults = blueprint.get(KEY_DEFAULTS, {})
    cohorts = blueprint.get(KEY_COHORTS, [])
    required_fields = list(blueprint.get(KEY_REQUIRED_FIELDS, []))
    required_set = set(required_fields)
    exceptions_raw = list(intent.get(KEY_EXCEPTIONS, [])) if intent is not None else []
    exceptions: list[Mapping[str, Any]] = []
    for idx, exc in enumerate(exceptions_raw):
        if INTERNAL_EXPIRES_DT in exc and INTERNAL_HAS_VALUE in exc:
            exceptions.append(exc)
        else:
            norm_intent, intent_errs = validate_intent_data({KEY_EXCEPTIONS: [dict(exc)]})
            if intent_errs:
                raise schema.SchemaValidationError(
                    f"intent.{KEY_EXCEPTIONS}[{idx}]: " + "; ".join(intent_errs),
                    errors=intent_errs,
                )
            exceptions.append(norm_intent[KEY_EXCEPTIONS][0])

    # Pre-index exceptions by field and precompile fnmatch glob regexes once.
    exceptions_by_field: dict[str, list[tuple[Mapping[str, Any], tuple[re.Pattern[str], ...]]]] = {}
    for exc in exceptions:
        compiled_pats = _compile_glob_patterns(exc[KEY_CLUSTERS])
        exceptions_by_field.setdefault(exc[KEY_FIELD], []).append((exc, compiled_pats))

    # Pre-compile cohort matchers and index cohort sets once.
    compiled_cohorts = [
        (cohort[schema.KEY_NAME], cohort[KEY_SET], *_compile_cohort_match(cohort[KEY_MATCH]))
        for cohort in cohorts
    ]
    cohort_sets: dict[str, Mapping[str, Any]] = {name: c_set for name, c_set, *_ in compiled_cohorts}

    # Cache resolved (expected, field_source, sorted_items) by tuple(matched_cohorts).
    resolved_cache: dict[
        tuple[str, ...],
        tuple[dict[str, Any], dict[str, str], tuple[tuple[str, Any], ...]],
    ] = {}

    def _resolve_expected(
        cohort_key: tuple[str, ...],
    ) -> tuple[dict[str, Any], dict[str, str], tuple[tuple[str, Any], ...]]:
        cached = resolved_cache.get(cohort_key)
        if cached is not None:
            return cached
        expected: dict[str, Any] = copy.deepcopy(dict(defaults))
        field_source: dict[str, str] = {k: SOURCE_DEFAULTS for k in defaults}
        for cname in cohort_key:
            for key, val in cohort_sets[cname].items():
                expected[key] = copy.deepcopy(val)
                field_source[key] = cname
        entry = (expected, field_source, tuple(sorted(expected.items())))
        resolved_cache[cohort_key] = entry
        return entry

    clusters = _normalize_facts_input(raw_facts)
    cluster_meta: dict[str, dict[str, Any]] = {}
    compliant: list[dict[str, Any]] = []
    drifted: list[dict[str, Any]] = []
    excepted: list[dict[str, Any]] = []
    expired_exceptions: list[dict[str, Any]] = []
    unevaluated: list[dict[str, Any]] = []
    warnings: list[str] = []

    for cluster_name, facts in clusters:
        labels = _extract_labels(facts) if compiled_cohorts else {}
        env_cached: str | None = None
        ap_cached: bool | None = None
        ap_loaded = False
        regions_cached: set[str] | None = None

        matched_cohorts: list[str] = []
        for c_name, _c_set, env_set, ap_val, region_set, label_items, name_regexes in compiled_cohorts:
            if env_set is not None:
                if env_cached is None:
                    env_cached = _extract_env(facts, labels)
                if env_cached not in env_set:
                    continue
            if ap_val is not None:
                if not ap_loaded:
                    actual_ap = _extract_autopilot(facts)
                    ap_cached = False if actual_ap is None else actual_ap
                    ap_loaded = True
                if ap_cached != ap_val:
                    continue
            if region_set is not None:
                if regions_cached is None:
                    regions_cached = _extract_region_candidates(facts)
                if not (regions_cached & region_set):
                    continue
            if label_items is not None:
                if any(labels.get(k) != v for k, v in label_items):
                    continue
            if name_regexes is not None:
                if not any(rx.match(cluster_name) is not None for rx in name_regexes):
                    continue
            matched_cohorts.append(c_name)

        expected, field_source, sorted_expected = _resolve_expected(tuple(matched_cohorts))

        meta_entry: dict[str, Any] = {
            OUT_MATCHED_COHORTS: matched_cohorts,
            OUT_EXPECTED: dict(expected),
        }
        raw_loc = facts.get(MATCH_REGION) or facts.get(FACT_LOCATION_KEY)
        if isinstance(raw_loc, str) and raw_loc.strip():
            meta_entry[FACT_LOCATION_KEY] = raw_loc.strip()
        cluster_meta[cluster_name] = meta_entry

        missing_required: set[str] = set()
        for req_field in required_fields:
            found, actual = get_fact_value(facts, req_field)
            if not found or actual is None:
                missing_required.add(req_field)
                unevaluated.append({
                    OUT_CLUSTER: cluster_name,
                    KEY_FIELD: req_field,
                    OUT_REQUIRED: True,
                    OUT_EXPECTED: expected.get(req_field),
                    OUT_COHORT: field_source.get(req_field, SOURCE_DEFAULTS),
                    schema.KEY_REASON: REASON_MISSING_REQUIRED,
                })

        for field, exp_val in sorted_expected:
            if field in missing_required:
                continue
            cohort_name = field_source[field]
            found, raw_actual = get_fact_value(facts, field)
            actual = _normalize_scalar_or_json(raw_actual) if found else None

            active_exc: Mapping[str, Any] | None = None
            expired_exc: Mapping[str, Any] | None = None
            field_excs = exceptions_by_field.get(field)
            if field_excs:
                for exc, compiled_pats in field_excs:
                    if not any(rx.match(cluster_name) is not None for rx in compiled_pats):
                        continue
                    if exc.get(INTERNAL_HAS_VALUE) and not schema.values_equal(
                        actual, exc.get(KEY_VALUE)
                    ):
                        continue
                    exp_dt = exc.get(INTERNAL_EXPIRES_DT)
                    if exp_dt is not None and evaluated_now > exp_dt:
                        expired_exc = exc
                    elif active_exc is None:
                        active_exc = exc

            if found and schema.values_equal(actual, exp_val):
                compliant.append({
                    OUT_CLUSTER: cluster_name,
                    KEY_FIELD: field,
                    OUT_EXPECTED: exp_val,
                    OUT_ACTUAL: actual,
                    OUT_COHORT: cohort_name,
                })
                if expired_exc is not None:
                    warn = (
                        f"exception '{expired_exc[schema.KEY_ID]}' for {cluster_name}.{field} "
                        f"expired on {expired_exc[KEY_EXPIRES_AT]} (cluster is now compliant)"
                    )
                    warnings.append(warn)
                    expired_exceptions.append({
                        OUT_CLUSTER: cluster_name,
                        KEY_FIELD: field,
                        OUT_EXCEPTION_ID: expired_exc[schema.KEY_ID],
                        KEY_OWNER: expired_exc.get(KEY_OWNER, ""),
                        schema.KEY_REASON: expired_exc[schema.KEY_REASON],
                        KEY_EXPIRES_AT: expired_exc[KEY_EXPIRES_AT],
                        OUT_EXPECTED: exp_val,
                        OUT_ACTUAL: actual,
                        OUT_COHORT: cohort_name,
                        OUT_WARNING: warn,
                    })
                continue

            if not found and field in required_set:
                continue

            if active_exc is not None:
                excepted.append({
                    OUT_CLUSTER: cluster_name,
                    KEY_FIELD: field,
                    OUT_EXPECTED: exp_val,
                    OUT_ACTUAL: actual,
                    OUT_COHORT: cohort_name,
                    OUT_EXCEPTION_ID: active_exc[schema.KEY_ID],
                    schema.KEY_REASON: active_exc[schema.KEY_REASON],
                    KEY_OWNER: active_exc.get(KEY_OWNER, ""),
                    KEY_EXPIRES_AT: active_exc.get(KEY_EXPIRES_AT),
                })
                continue

            drift_entry: dict[str, Any] = {
                OUT_CLUSTER: cluster_name,
                KEY_FIELD: field,
                OUT_EXPECTED: exp_val,
                OUT_ACTUAL: actual,
                OUT_COHORT: cohort_name,
            }
            if expired_exc is not None:
                warn = (
                    f"exception '{expired_exc[schema.KEY_ID]}' for {cluster_name}.{field} "
                    f"expired on {expired_exc[KEY_EXPIRES_AT]}; flagging as drift"
                )
                warnings.append(warn)
                drift_entry[OUT_EXPIRED_EXCEPTION_ID] = expired_exc[schema.KEY_ID]
                drift_entry[OUT_WARNING] = warn
                expired_exceptions.append({
                    OUT_CLUSTER: cluster_name,
                    KEY_FIELD: field,
                    OUT_EXCEPTION_ID: expired_exc[schema.KEY_ID],
                    KEY_OWNER: expired_exc.get(KEY_OWNER, ""),
                    schema.KEY_REASON: expired_exc[schema.KEY_REASON],
                    KEY_EXPIRES_AT: expired_exc[KEY_EXPIRES_AT],
                    OUT_EXPECTED: exp_val,
                    OUT_ACTUAL: actual,
                    OUT_COHORT: cohort_name,
                    OUT_WARNING: warn,
                })
            drifted.append(drift_entry)

    return {
        schema.KEY_SCHEMA: schema.BLUEPRINT_DIFF_SCHEMA,
        OUT_EVALUATED_AT: schema.utc_now_iso(evaluated_now),
        OUT_CLUSTERS_EVALUATED: len(clusters),
        OUT_SUMMARY: {
            OUT_COMPLIANT: len(compliant),
            OUT_DRIFTED: len(drifted),
            OUT_EXCEPTED: len(excepted),
            OUT_EXPIRED_EXCEPTIONS: len(expired_exceptions),
            OUT_UNEVALUATED: len(unevaluated),
        },
        KEY_CLUSTERS: cluster_meta,
        OUT_COMPLIANT: compliant,
        OUT_DRIFTED: drifted,
        OUT_EXCEPTED: excepted,
        OUT_EXPIRED_EXCEPTIONS: expired_exceptions,
        OUT_UNEVALUATED: unevaluated,
        OUT_WARNINGS: warnings,
    }


def _strip_zone_to_region(location: str) -> str:
    match = GCP_ZONE_RE.match(location.strip())
    return match.group(1) if match is not None else location.strip()


def _entry_region(entry: Mapping[str, Any], clusters_meta: Mapping[str, Any]) -> str:
    direct = entry.get(MATCH_REGION) or entry.get(FACT_LOCATION_KEY)
    if isinstance(direct, str) and direct.strip():
        return _strip_zone_to_region(direct)
    cluster = str(entry.get(OUT_CLUSTER) or "").strip()
    meta = clusters_meta.get(cluster)
    if isinstance(meta, Mapping):
        meta_loc = meta.get(MATCH_REGION) or meta.get(FACT_LOCATION_KEY)
        if isinstance(meta_loc, str) and meta_loc.strip():
            return _strip_zone_to_region(meta_loc)
    if cluster.startswith("gke_"):
        parts = cluster.split("_")
        if len(parts) == 4 and parts[2]:
            return _strip_zone_to_region(parts[2])
    if cluster.count("/") == 2:
        parts = cluster.split("/")
        if parts[1]:
            return _strip_zone_to_region(parts[1])
    return "unknown"


def _entry_group_key(entry: Mapping[str, Any], group_by: str, clusters_meta: Mapping[str, Any]) -> str:
    if group_by == "field":
        return str(entry.get(KEY_FIELD) or "unknown")
    if group_by == "cohort":
        return str(entry.get(OUT_COHORT) or SOURCE_DEFAULTS)
    if group_by == "region":
        return _entry_region(entry, clusters_meta)
    return str(entry.get(OUT_CLUSTER) or "unknown")


def summarize_diff(
    report: dict[str, Any],
    *,
    only_drifted: bool = False,
    limit: int | None = None,
    group_by: str = "",
) -> dict[str, Any]:
    """Produce a compact summary of a `diff_blueprint` report without `compliant` or `clusters` payloads."""
    if limit is not None and limit < 0:
        raise schema.SchemaValidationError("limit must be >= 0")
    norm_group = (group_by or "").strip().lower()
    if norm_group not in ALLOWED_SUMMARIZE_GROUP_BY:
        allowed = ", ".join(sorted(k for k in ALLOWED_SUMMARIZE_GROUP_BY if k))
        raise schema.SchemaValidationError(f"Unsupported group_by {group_by!r}; expected one of: {allowed}")

    clusters_meta = report.get(KEY_CLUSTERS) if isinstance(report.get(KEY_CLUSTERS), Mapping) else {}
    raw_drifted = list(report.get(OUT_DRIFTED) or [])
    truncated = False

    def _slice(items: list[Any]) -> list[Any]:
        nonlocal truncated
        if limit is not None and len(items) > limit:
            truncated = True
            return items[:limit]
        return list(items)

    out: dict[str, Any] = {
        schema.KEY_SCHEMA: report.get(schema.KEY_SCHEMA, schema.BLUEPRINT_DIFF_SCHEMA),
        OUT_EVALUATED_AT: report.get(OUT_EVALUATED_AT, ""),
        OUT_CLUSTERS_EVALUATED: report.get(OUT_CLUSTERS_EVALUATED, 0),
        OUT_SUMMARY: dict(report.get(OUT_SUMMARY) or {}),
        OUT_SUMMARIZED: True,
        OUT_ONLY_DRIFTED: bool(only_drifted),
        OUT_DRIFTED: _slice(raw_drifted),
    }
    if not only_drifted:
        out[OUT_EXCEPTED] = _slice(list(report.get(OUT_EXCEPTED) or []))
        out[OUT_EXPIRED_EXCEPTIONS] = _slice(list(report.get(OUT_EXPIRED_EXCEPTIONS) or []))
        out[OUT_UNEVALUATED] = _slice(list(report.get(OUT_UNEVALUATED) or []))
        out[OUT_WARNINGS] = _slice(list(report.get(OUT_WARNINGS) or []))
    if limit is not None:
        out[OUT_LIMIT] = limit
    out[OUT_TRUNCATED] = truncated
    if norm_group:
        counts: dict[str, int] = {}
        for entry in raw_drifted:
            if isinstance(entry, Mapping):
                key = _entry_group_key(entry, norm_group, clusters_meta)
                counts[key] = counts.get(key, 0) + 1
        out[OUT_GROUP_BY] = norm_group
        out[OUT_GROUPS] = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    return out
