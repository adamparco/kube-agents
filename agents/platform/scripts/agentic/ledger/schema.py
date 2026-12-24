"""Schema validation and canonicalization for the P5 outcome ledger.

Implements ``kube-agents.outcome/v1`` validation, keeping modeled and verified
monthly savings strictly separate and rejecting negative counts or costs,
non-finite numbers, and invalid status or state transitions.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from typing import Any

RECEIPT_GAP_NOTE = (
    "Fleet Query receipt gaps: {omitted} omitted (cached, unsupported or over sample limit); "
    "{invalid} invalid bundles."
)
OUTCOME_SCHEMA = "kube-agents.outcome/v1"
CHAT_SCHEMA = "kube-agents.chat/v1"
EVIDENCE_SCHEMA = "kube-agents.evidence/v1"
REFINEMENT_SCHEMA = "kube-agents.refinement/v1"
VALUE_SUMMARY_SCHEMA = "kube-agents.value-summary/v1"

ALLOWED_TRIGGER_KINDS = frozenset({"chat", "schedule", "event", "pr"})
ALLOWED_STATUSES = frozenset(
    {"clean", "findings", "proposed", "verified", "reverted", "error", "blocked"}
)
SORTED_STATUSES = tuple(sorted(ALLOWED_STATUSES))
UNRESOLVED_STATUSES = frozenset({"findings", "proposed", "blocked"})
ALLOWED_PR_STATES = frozenset({"none", "open", "merged", "closed"})
ALLOWED_RISK_LEVELS = frozenset({"", "low", "medium", "high", "critical", "unknown"})

STATUS_CLEAN = "clean"
STATUS_FINDINGS = "findings"
STATUS_PROPOSED = "proposed"
STATUS_VERIFIED = "verified"
STATUS_REVERTED = "reverted"
STATUS_ERROR = "error"
STATUS_BLOCKED = "blocked"

PR_STATE_NONE = "none"
PR_STATE_OPEN = "open"
PR_STATE_MERGED = "merged"
PR_STATE_CLOSED = "closed"

TRIGGER_CHAT = "chat"
TRIGGER_SCHEDULE = "schedule"
TRIGGER_EVENT = "event"
TRIGGER_PR = "pr"
LEGACY_POSTMERGE_PREFIX = "legacy-postmerge-"

CAPABILITY_KIND_RESPONDER = "responder"

# Impact keys that would collapse modeled and verified savings into one number.
FORBIDDEN_MERGED_IMPACT_KEYS = frozenset(
    {
        "total_monthly_usd",
        "combined_monthly_usd",
        "savings_monthly_usd",
        "monthly_usd",
        "total_savings_usd",
    }
)

MAX_ID_LEN = 256
MAX_TEXT_LEN = 8192
MAX_EXCERPT_LEN = 4096
MAX_LIST_ITEMS = 1000
MAX_USD = 1_000_000_000_000.0
MAX_USD_ROLLUP = 1_000_000_000_000_000.0
MAX_SAFE_INT = 1 << 53
MAX_TRIAGE_SECONDS = 3650.0 * 86400.0
SHA256_HEX_LEN = 64
DIGEST_PREFIX_LEN = 16
DAYS_PER_MONTH = 30.0
MIN_WINDOW_DAYS = 1
MAX_WINDOW_DAYS = 3650
MAX_RAW_WINDOW_DAYS = 90
USD_ROUND_DIGITS = 2
COST_ROUND_DIGITS = 4
RATE_ROUND_DIGITS = 4
LATENCY_ROUND_DIGITS = 3

UTC_ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
UTC_Z_SUFFIX = "Z"
UTC_OFFSET_SUFFIX = "+00:00"
FINDING_REF_PREFIX = "finding:"
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
FORBIDDEN_RUN_ID_CHARS = frozenset({"/", "\\", "\x00"})
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z")
PACK_NAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
PACK_FILTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
ALLOWED_PR_URL_SCHEMES = ("http://", "https://")


class ValidationError(ValueError):
    """Raised when an outcome record violates ``kube-agents.outcome/v1``."""


def is_pr_review(trigger_kind: str, run_id: str) -> bool:
    return trigger_kind == TRIGGER_PR and not run_id.startswith(LEGACY_POSTMERGE_PREFIX)


def is_verified(status: str, pr_state: str, is_review: bool) -> bool:
    return not is_review and status == STATUS_VERIFIED and pr_state in (PR_STATE_MERGED, PR_STATE_NONE)


def utc_now_iso() -> str:
    """Return the current UTC timestamp formatted as fixed-width RFC 3339."""
    return datetime.now(timezone.utc).strftime(UTC_ISO_FORMAT)


def parse_timestamp(value: Any, field_name: str = "timestamp") -> datetime:
    """Parse an ISO-8601 timestamp string into a UTC-aware ``datetime``."""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field_name} must be a non-empty ISO-8601 string")
    text = value.strip()
    if text.endswith(UTC_Z_SUFFIX):
        text = text[:-1] + UTC_OFFSET_SUFFIX
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(f"{field_name} is not a valid ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_timestamp(value: Any, field_name: str = "timestamp") -> str:
    """Normalize an ISO-8601 timestamp to fixed-width UTC ``YYYY-MM-DDTHH:MM:SSZ``."""
    dt = parse_timestamp(value, field_name=field_name)
    return f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}Z"


def canonical_json(obj: Any) -> str:
    """Serialize ``obj`` to deterministic compact JSON for hashing and comparison."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def sha256_hex(data: bytes | str) -> str:
    """Return the lowercase SHA-256 hex digest of ``data``."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def sanitize_pack_filename(capability: str) -> str:
    """Convert a capability identifier into a single path-safe filename stem."""
    cleaned = PACK_NAME_SAFE_RE.sub("-", capability.strip()).strip(".-")
    return cleaned or "unknown-capability"


def _require_str(value: Any, field_name: str, *, max_len: int, allow_empty: bool = True) -> str:
    if value is None and allow_empty:
        return ""
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string")
    trimmed = value.strip()
    if not allow_empty and not trimmed:
        raise ValidationError(f"{field_name} must be non-empty")
    if len(trimmed) > max_len:
        raise ValidationError(f"{field_name} exceeds maximum length of {max_len}")
    return trimmed


def _require_non_negative_int(
    value: Any, field_name: str, *, max_value: int = MAX_SAFE_INT
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field_name} must be an integer")
    if value < 0:
        raise ValidationError(f"{field_name} must be non-negative")
    if value > max_value:
        raise ValidationError(f"{field_name} exceeds maximum of {max_value}")
    return value


def _require_non_negative_float(
    value: Any, field_name: str, *, max_value: float = MAX_USD
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{field_name} must be a number")
    try:
        num = float(value)
    except OverflowError as exc:
        raise ValidationError(f"{field_name} is out of range") from exc
    if not math.isfinite(num) or num < 0.0:
        raise ValidationError(f"{field_name} must be a finite non-negative number")
    if num > max_value:
        raise ValidationError(f"{field_name} exceeds maximum of {max_value:g}")
    return num


def validate_usd(value: Any, field_name: str, *, max_value: float = MAX_USD) -> float:
    """Validate a finite non-negative USD amount within ``[0, max_value]``."""
    return _require_non_negative_float(value, field_name, max_value=max_value)


def validate_window_days(days: Any, field_name: str = "days") -> int:
    """Validate a rolling window length in ``[MIN_WINDOW_DAYS, MAX_WINDOW_DAYS]``."""
    if isinstance(days, bool) or not isinstance(days, int):
        raise ValidationError(f"{field_name} must be an integer")
    if days < MIN_WINDOW_DAYS or days > MAX_WINDOW_DAYS:
        raise ValidationError(
            f"{field_name} must be between {MIN_WINDOW_DAYS} and {MAX_WINDOW_DAYS}"
        )
    return days


def validate_pack_filter(pack: Any) -> str | None:
    """Validate an optional capability/pack filter identifier."""
    if pack is None:
        return None
    if not isinstance(pack, str):
        raise ValidationError("pack must be a string")
    trimmed = pack.strip()
    if not trimmed:
        return None
    if not PACK_FILTER_RE.match(trimmed):
        raise ValidationError(
            "pack must start with an alphanumeric character and contain only "
            "letters, digits, '.', '_', or '-' (max 128 chars)"
        )
    return trimmed


def _require_str_list(value: Any, field_name: str, *, max_len: int = MAX_ID_LEN) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValidationError(f"{field_name} must be a list of strings")
    if len(value) > MAX_LIST_ITEMS:
        raise ValidationError(f"{field_name} exceeds maximum of {MAX_LIST_ITEMS} items")
    out: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str):
            raise ValidationError(f"{field_name}[{idx}] must be a string")
        trimmed = item.strip()
        if len(trimmed) > max_len:
            raise ValidationError(f"{field_name}[{idx}] exceeds maximum length of {max_len}")
        if trimmed:
            out.append(trimmed)
    return out


def validate_run_id(value: Any) -> str:
    """Validate a ``run_id`` for safe storage and URL path addressing."""
    run_id = _require_str(value, "run_id", max_len=MAX_ID_LEN, allow_empty=False)
    if CONTROL_CHAR_RE.search(run_id):
        raise ValidationError("run_id must not contain control characters")
    if any(ch in run_id for ch in FORBIDDEN_RUN_ID_CHARS):
        raise ValidationError("run_id must not contain path separators")
    if run_id in {".", ".."}:
        raise ValidationError("run_id must not be a relative path segment")
    return run_id


def _normalize_scope(raw_scope: Any) -> dict[str, Any]:
    if raw_scope is None:
        return {"clusters": [], "namespaces": [], "repo": ""}
    if not isinstance(raw_scope, dict):
        raise ValidationError("scope must be an object")
    scope: dict[str, Any] = {
        "clusters": _require_str_list(raw_scope.get("clusters"), "scope.clusters"),
        "namespaces": _require_str_list(raw_scope.get("namespaces"), "scope.namespaces"),
        "repo": _require_str(raw_scope.get("repo", ""), "scope.repo", max_len=MAX_ID_LEN),
    }
    if "cluster_count" in raw_scope and raw_scope["cluster_count"] is not None:
        scope["cluster_count"] = _require_non_negative_int(
            raw_scope["cluster_count"], "scope.cluster_count"
        )
    if "cohort" in raw_scope and raw_scope["cohort"] is not None:
        scope["cohort"] = _require_str(raw_scope["cohort"], "scope.cohort", max_len=MAX_ID_LEN)
    if "clusters_truncated" in raw_scope and raw_scope["clusters_truncated"] is not None:
        truncated = raw_scope["clusters_truncated"]
        if not isinstance(truncated, bool):
            raise ValidationError("scope.clusters_truncated must be a boolean")
        scope["clusters_truncated"] = truncated
    return scope


def _normalize_receipts(raw_receipts: Any) -> list[dict[str, Any]]:
    if raw_receipts is None:
        return []
    if not isinstance(raw_receipts, list):
        raise ValidationError("command_receipts must be a list")
    if len(raw_receipts) > MAX_LIST_ITEMS:
        raise ValidationError(f"command_receipts exceeds maximum of {MAX_LIST_ITEMS} items")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_receipts):
        prefix = f"command_receipts[{idx}]"
        if not isinstance(item, dict):
            raise ValidationError(f"{prefix} must be an object")
        exit_code = item.get("exit_code", 0)
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            raise ValidationError(f"{prefix}.exit_code must be an integer")
        if abs(exit_code) > MAX_SAFE_INT:
            raise ValidationError(f"{prefix}.exit_code exceeds safe integer bounds")
        raw_ts = item.get("timestamp", "")
        ts = normalize_timestamp(raw_ts, f"{prefix}.timestamp") if raw_ts else ""
        digest = _require_str(
            item.get("stdout_sha256", ""), f"{prefix}.stdout_sha256", max_len=MAX_ID_LEN
        ).lower()
        out.append(
            {
                "command": _require_str(
                    item.get("command", ""), f"{prefix}.command", max_len=MAX_TEXT_LEN
                ),
                "exit_code": exit_code,
                "timestamp": ts,
                "stdout_sha256": digest,
                "excerpt": _require_str(
                    item.get("excerpt", ""), f"{prefix}.excerpt", max_len=MAX_EXCERPT_LEN
                ),
            }
        )
    return out


def _normalize_token_usage(raw_usage: Any) -> dict[str, Any]:
    if raw_usage is None:
        return {"input_tokens": 0, "output_tokens": 0, "model": "", "cost_usd": 0.0}
    if not isinstance(raw_usage, dict):
        raise ValidationError("token_usage must be an object")
    return {
        "input_tokens": _require_non_negative_int(
            raw_usage.get("input_tokens", 0), "token_usage.input_tokens"
        ),
        "output_tokens": _require_non_negative_int(
            raw_usage.get("output_tokens", 0), "token_usage.output_tokens"
        ),
        "model": _require_str(raw_usage.get("model", ""), "token_usage.model", max_len=MAX_ID_LEN),
        "cost_usd": _require_non_negative_float(
            raw_usage.get("cost_usd", 0.0), "token_usage.cost_usd"
        ),
    }


def _normalize_pr(raw_pr: Any) -> dict[str, Any]:
    if raw_pr is None:
        return {
            "forge": "",
            "repo": "",
            "number": None,
            "url": "",
            "state": PR_STATE_NONE,
            "edited_by_human": False,
            "risk_level": "",
        }
    if not isinstance(raw_pr, dict):
        raise ValidationError("pr must be an object")
    state = _require_str(raw_pr.get("state", PR_STATE_NONE), "pr.state", max_len=MAX_ID_LEN).lower()
    if state not in ALLOWED_PR_STATES:
        raise ValidationError(
            f"pr.state must be one of {sorted(ALLOWED_PR_STATES)}, got {state!r}"
        )
    number = raw_pr.get("number")
    if number is not None:
        number = _require_non_negative_int(number, "pr.number")
    edited = raw_pr.get("edited_by_human", False)
    if not isinstance(edited, bool):
        raise ValidationError("pr.edited_by_human must be a boolean")
    risk_level = _require_str(
        raw_pr.get("risk_level", ""), "pr.risk_level", max_len=MAX_ID_LEN
    ).lower()
    if risk_level not in ALLOWED_RISK_LEVELS:
        raise ValidationError(
            f"pr.risk_level must be one of {sorted(r for r in ALLOWED_RISK_LEVELS if r)}, got {risk_level!r}"
        )
    pr_url = _require_str(raw_pr.get("url", ""), "pr.url", max_len=MAX_TEXT_LEN)
    if pr_url and not pr_url.lower().startswith(ALLOWED_PR_URL_SCHEMES):
        raise ValidationError("pr.url must use http:// or https://")
    pr_out: dict[str, Any] = {
        "forge": _require_str(raw_pr.get("forge", ""), "pr.forge", max_len=MAX_ID_LEN),
        "repo": _require_str(raw_pr.get("repo", ""), "pr.repo", max_len=MAX_ID_LEN),
        "number": number,
        "url": pr_url,
        "state": state,
        "edited_by_human": edited,
        "risk_level": risk_level,
    }
    for ts_key in ("merged_at", "closed_at", "reverted_at"):
        raw_ts = raw_pr.get(ts_key)
        if raw_ts:
            pr_out[ts_key] = normalize_timestamp(raw_ts, f"pr.{ts_key}")
    return pr_out


def _normalize_impact(raw_impact: Any) -> dict[str, Any]:
    if raw_impact is None:
        return {
            "modeled_monthly_usd": 0.0,
            "verified_monthly_usd": 0.0,
            "findings_count": 0,
            "findings_fixed": 0,
            "incidents_avoided": 0,
            "unit_notes": "",
        }
    if not isinstance(raw_impact, dict):
        raise ValidationError("impact must be an object")
    forbidden = sorted(FORBIDDEN_MERGED_IMPACT_KEYS.intersection(raw_impact.keys()))
    if forbidden:
        raise ValidationError(
            f"impact must keep modeled_monthly_usd and verified_monthly_usd separate; "
            f"forbidden merged key(s): {', '.join(forbidden)}"
        )
    return {
        "modeled_monthly_usd": _require_non_negative_float(
            raw_impact.get("modeled_monthly_usd", 0.0), "impact.modeled_monthly_usd"
        ),
        "verified_monthly_usd": _require_non_negative_float(
            raw_impact.get("verified_monthly_usd", 0.0), "impact.verified_monthly_usd"
        ),
        "findings_count": _require_non_negative_int(
            raw_impact.get("findings_count", 0), "impact.findings_count"
        ),
        "findings_fixed": _require_non_negative_int(
            raw_impact.get("findings_fixed", 0), "impact.findings_fixed"
        ),
        "incidents_avoided": _require_non_negative_int(
            raw_impact.get("incidents_avoided", 0), "impact.incidents_avoided"
        ),
        "unit_notes": _require_str(
            raw_impact.get("unit_notes", ""), "impact.unit_notes", max_len=MAX_TEXT_LEN
        ),
    }


def extract_unresolved_finding_keys(record: dict[str, Any]) -> list[str]:
    """Extract deterministic unresolved finding keys from a normalized outcome record."""
    if record["status"] not in UNRESOLVED_STATUSES:
        return []
    impact = record["impact"]
    if impact["findings_count"] > 0 and impact["findings_fixed"] >= impact["findings_count"]:
        return []
    keys: set[str] = set()
    for fid in record.get("finding_ids") or ():
        if fid:
            keys.add(fid)
    for ref in record.get("evidence_refs") or ():
        if ref.startswith(FINDING_REF_PREFIX):
            suffix = ref[len(FINDING_REF_PREFIX) :].strip()
            if suffix:
                keys.add(suffix)
    if not keys and impact["findings_count"] > impact["findings_fixed"]:
        summary = record.get("verdict_summary", "").strip()
        if summary:
            keys.add(f"summary:{sha256_hex(summary.lower())[:DIGEST_PREFIX_LEN]}")
    return sorted(keys)


def validate_and_normalize_outcome(raw: Any) -> dict[str, Any]:
    """Validate and normalize a ``kube-agents.outcome/v1`` payload."""
    if not isinstance(raw, dict):
        raise ValidationError("outcome record must be a JSON object")
    schema = raw.get("schema")
    if schema != OUTCOME_SCHEMA:
        raise ValidationError(f"schema must be {OUTCOME_SCHEMA!r}, got {schema!r}")
    run_id = validate_run_id(raw.get("run_id"))
    timestamp = normalize_timestamp(raw.get("timestamp"), "timestamp")
    capability = _require_str(raw.get("capability"), "capability", max_len=MAX_ID_LEN, allow_empty=False)
    capability_kind = _require_str(
        raw.get("capability_kind", ""), "capability_kind", max_len=MAX_ID_LEN
    ).lower()
    criteria_revision = _require_str(
        raw.get("criteria_revision", ""), "criteria_revision", max_len=MAX_ID_LEN
    )
    trigger_kind = _require_str(
        raw.get("trigger_kind"), "trigger_kind", max_len=MAX_ID_LEN, allow_empty=False
    ).lower()
    if trigger_kind not in ALLOWED_TRIGGER_KINDS:
        raise ValidationError(
            f"trigger_kind must be one of {sorted(ALLOWED_TRIGGER_KINDS)}, got {trigger_kind!r}"
        )
    trigger_id = _require_str(raw.get("trigger_id", ""), "trigger_id", max_len=MAX_ID_LEN)
    status = _require_str(raw.get("status"), "status", max_len=MAX_ID_LEN, allow_empty=False).lower()
    if status not in ALLOWED_STATUSES:
        raise ValidationError(
            f"status must be one of {sorted(ALLOWED_STATUSES)}, got {status!r}"
        )
    latency_ms = _require_non_negative_int(raw.get("latency_ms", 0), "latency_ms")
    raw_triage = raw.get("time_to_triage_s")
    time_to_triage_s = (
        None
        if raw_triage is None
        else _require_non_negative_float(
            raw_triage, "time_to_triage_s", max_value=MAX_TRIAGE_SECONDS
        )
    )
    normalized: dict[str, Any] = {
        "schema": OUTCOME_SCHEMA,
        "run_id": run_id,
        "timestamp": timestamp,
        "capability": capability,
        "capability_kind": capability_kind,
        "criteria_revision": criteria_revision,
        "trigger_kind": trigger_kind,
        "trigger_id": trigger_id,
        "scope": _normalize_scope(raw.get("scope")),
        "status": status,
        "command_receipts": _normalize_receipts(raw.get("command_receipts")),
        "evidence_refs": _require_str_list(
            raw.get("evidence_refs"), "evidence_refs", max_len=MAX_TEXT_LEN
        ),
        "token_usage": _normalize_token_usage(raw.get("token_usage")),
        "latency_ms": latency_ms,
        "time_to_triage_s": time_to_triage_s,
        "pr": _normalize_pr(raw.get("pr")),
        "impact": _normalize_impact(raw.get("impact")),
        "verdict_summary": _require_str(
            raw.get("verdict_summary", ""), "verdict_summary", max_len=MAX_TEXT_LEN
        ),
    }
    gaps = raw.get("receipt_gaps")
    if gaps is not None:
        if not isinstance(gaps, dict):
            raise ValidationError("receipt_gaps must be an object")
        note = RECEIPT_GAP_NOTE.format(
            omitted=_require_non_negative_int(gaps.get("omitted"), "receipt_gaps.omitted"),
            invalid=_require_non_negative_int(gaps.get("invalid"), "receipt_gaps.invalid"),
        )
        refs = normalized["evidence_refs"]
        if note not in refs:
            if len(refs) >= MAX_LIST_ITEMS:
                raise ValidationError("evidence_refs has no room for receipt gaps")
            refs.append(note)
    if "finding_ids" in raw and raw["finding_ids"] is not None:
        normalized["finding_ids"] = _require_str_list(
            raw["finding_ids"], "finding_ids", max_len=MAX_ID_LEN
        )
    if "session_id" in raw and raw["session_id"] is not None:
        normalized["session_id"] = _require_str(
            raw["session_id"], "session_id", max_len=MAX_ID_LEN
        )
    return normalized


def merge_lifecycle_update(existing: dict[str, Any], raw_update: dict[str, Any]) -> dict[str, Any]:
    """Preserve omitted nested fields when updating an existing ``run_id``.

    Explicitly provided values (including ``0.0`` or empty lists) always win so
    callers can zero out ``verified_monthly_usd`` on revert or replace receipts.
    """
    if not isinstance(raw_update, dict):
        return raw_update
    merged = dict(raw_update)
    for section in ("scope", "token_usage", "pr", "impact"):
        if section not in raw_update or raw_update[section] is None:
            merged[section] = dict(existing[section])
        elif isinstance(raw_update[section], dict) and isinstance(existing.get(section), dict):
            combined = dict(existing[section])
            combined.update(raw_update[section])
            merged[section] = combined
    for field_name in ("command_receipts", "evidence_refs", "finding_ids"):
        if field_name not in raw_update and field_name in existing:
            merged[field_name] = list(existing[field_name])
    if "session_id" not in raw_update and "session_id" in existing:
        merged["session_id"] = existing["session_id"]
    return merged
