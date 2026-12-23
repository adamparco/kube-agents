"""Core schemas, normalization helpers, validation, and A2A trigger envelope."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

SIGNAL_SCHEMA = "kube-agents.signal/v1"
SNAPSHOT_SCHEMA = "kube-agents.snapshot/v1"
ADAPTER_SCHEMA = "kube-agents.signal-adapter/v1"
SNAPSHOT_SPEC_SCHEMA = "kube-agents.snapshot-spec/v1"

VALID_KINDS = frozenset(
    {"alert", "k8s-event", "drift", "schedule", "pr-event", "advisory", "manual"}
)
VALID_STATES = frozenset({"firing", "resolved", "info"})
VALID_SEVERITIES = frozenset({"critical", "warning", "info", "unknown"})
SEVERITY_RANK: dict[str, int] = {
    "unknown": 0,
    "info": 1,
    "warning": 2,
    "critical": 3,
}
SEVERITY_CRITICAL = "critical"
SEVERITY_WARNING = "warning"
SEVERITY_INFO = "info"
SEVERITY_UNKNOWN = "unknown"

STATE_FIRING = "firing"
STATE_RESOLVED = "resolved"
STATE_INFO = "info"
KIND_K8S_EVENT = "k8s-event"
KIND_PR_EVENT = "pr-event"
SELF_BRANCH_PREFIXES = ("platform-agent/", "kube-agents/")

VALID_OWNER_SOURCES = frozenset(
    {"label", "annotation", "codeowners", "default", "none"}
)
OWNER_SOURCE_ANNOTATION = "annotation"
OWNER_SOURCE_LABEL = "label"
OWNER_SOURCE_CODEOWNERS = "codeowners"
OWNER_SOURCE_DEFAULT = "default"
OWNER_SOURCE_NONE = "none"

VALID_SNAPSHOT_STATUSES = frozenset(
    {"ok", "error", "timeout", "skipped", "truncated"}
)
SNAPSHOT_STATUS_OK = "ok"
SNAPSHOT_STATUS_ERROR = "error"
SNAPSHOT_STATUS_TIMEOUT = "timeout"
SNAPSHOT_STATUS_SKIPPED = "skipped"
SNAPSHOT_STATUS_TRUNCATED = "truncated"

DECISION_DISPATCH = "dispatch"
DECISION_DEDUPED = "deduped"
DECISION_FOLDED = "folded"
DECISION_RESOLVED_UPDATE = "resolved-update"
DECISION_RATE_LIMITED = "rate-limited"
DECISION_FILTERED = "filtered"
VALID_DECISIONS = frozenset(
    {
        DECISION_DISPATCH,
        DECISION_DEDUPED,
        DECISION_FOLDED,
        DECISION_RESOLVED_UPDATE,
        DECISION_RATE_LIMITED,
        DECISION_FILTERED,
    }
)
EMIT_ENVELOPE_DECISIONS = frozenset({DECISION_DISPATCH, DECISION_RESOLVED_UPDATE})

VALID_ADAPTER_NAMES = frozenset(
    {
        "cloud-monitoring",
        "alertmanager",
        "grafana",
        "datadog",
        "pagerduty",
        "generic",
        "pubsub",
        "k8s-event",
        "drift",
        "github-pr",
        "gitlab-mr",
    }
)

TARGET_KEYS = (
    "project",
    "location",
    "cluster",
    "namespace",
    "kind",
    "name",
    "workload",
    "node",
)
SNAPSHOT_TARGET_KEYS = ("project", "location", "cluster", "namespace", "name", "node")
EXTERNAL_KEYS = ("url", "incident_id", "monitor_id")
OWNER_KEYS = ("team", "channel", "contacts", "source")
RESERVED_INTERNAL_LABEL_KEYS = frozenset(
    {"affected_cluster_count", "affected_clusters", "incident_key"}
)

EXIT_OK = 0
EXIT_RUNTIME_ERROR = 1
EXIT_INVALID_INPUT = 2

EPISODE_HASH_LEN = 16
SNAPSHOT_ID_LEN = 16
SIGNAL_ID_LEN = 24
MAX_TITLE_LEN = 256
MAX_SUMMARY_LEN = 2048
MAX_EXCERPT_LEN = 4096
MAX_REASON_LEN = 128
MAX_DEDUPE_ID_LEN = 512
MAX_TARGET_FIELD_LEN = 253
MAX_LABEL_KEY_LEN = 253
MAX_LABEL_VALUE_LEN = 512
MAX_CHANGED_FILES = 500
MAX_URL_LEN = 1024
MAX_DNS_LABEL_LEN = 63
MAX_TASK_PARAMETERS = 16
MAX_TASK_PARAM_VALUE_LEN = 128
MAX_TRIGGER_PROMPT_LEN = 16384
MAX_IDEMPOTENCY_KEY_LEN = 512
MAX_IDEMPOTENCY_TOKEN_LEN = 64
TRUNCATION_SUFFIX = "..."

EPOCH_MS_THRESHOLD = 1_000_000_000_000
EPOCH_MS_DIVISOR = 1000.0
UTC_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
UTC_Z_SUFFIX = "Z"
UTC_OFFSET_SUFFIX = "+00:00"

DEFAULT_SOURCE_LABEL = "signal"
DEFAULT_TRIGGER_PROFILE = "platform"
DEFAULT_DELIVERY_MODE = "chat"
VALID_DELIVERY_MODES = frozenset({"chat", "local"})
TRIGGER_ORIGIN_BUILTIN = "builtin"
TRIGGER_SUBJECT_PREFIX = "a2a.trigger."
TRIGGER_SUBJECT_SUFFIX = ".submit"
TRIGGER_JOB_KEY_PREFIX = "sig-"
RESERVED_TRIGGER_SOURCES = frozenset({"schedule", "run-now"})
RESERVED_SOURCE_REWRITE_PREFIX = "signal-"
EPISODE_KEY_SEPARATOR = "/"
FOLD_KEY_SEPARATOR = "/"
INCIDENT_KEY_SEPARATOR = "/"
HASH_FIELD_SEPARATOR = "|"
FLEET_REGION_LABEL = "fleet"

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
SINGLE_LINE_WS_RE = re.compile(r"[\r\n\t]+")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
MULTILINE_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
PROMPT_CONTROL_TOKEN_RE = re.compile(
    r"<\|(?:im_start|im_end|system|user|assistant|endoftext)\|>", re.IGNORECASE
)
NON_DNS_LABEL_RE = re.compile(r"[^a-z0-9-]+")
MULTI_HYPHEN_RE = re.compile(r"-{2,}")
DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
ZONE_SUFFIX_RE = re.compile(r"-[a-z]$")
TASK_PARAM_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
NON_TASK_PARAM_CHAR_RE = re.compile(r"[^A-Za-z0-9._:-]+")
NON_IDEMPOTENCY_CHAR_RE = re.compile(r"[^A-Za-z0-9._-]+")
NON_ALNUM_PREFIX_RE = re.compile(r"^[^A-Za-z0-9]+")


def utc_now_iso(now: float | None = None) -> str:
    """Return a UTC RFC-3339 timestamp string."""
    if now is None:
        current = dt.datetime.now(dt.UTC)
    else:
        current = dt.datetime.fromtimestamp(now, tz=dt.UTC)
    return current.strftime(UTC_TIMESTAMP_FORMAT)


def normalize_timestamp(value: Any, fallback: str = "") -> str:
    """Convert ISO-8601 strings or Unix timestamps (s/ms) into UTC RFC-3339."""
    if value is None or value == "" or isinstance(value, bool):
        return fallback
    if isinstance(value, (int, float)):
        if value <= 0:
            return fallback
        seconds = float(value) / EPOCH_MS_DIVISOR if value >= EPOCH_MS_THRESHOLD else float(value)
        try:
            return dt.datetime.fromtimestamp(seconds, tz=dt.UTC).strftime(
                UTC_TIMESTAMP_FORMAT
            )
        except (OSError, OverflowError, ValueError):
            return fallback
    text = str(value).strip()
    if not text:
        return fallback
    if text.isdigit():
        return normalize_timestamp(int(text), fallback=fallback)
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None:
        return normalize_timestamp(numeric, fallback=fallback)
    candidate = text[:-1] + UTC_OFFSET_SUFFIX if text.endswith(UTC_Z_SUFFIX) else text
    try:
        parsed = dt.datetime.fromisoformat(candidate)
    except ValueError:
        return fallback
    if parsed.year <= 1:
        return fallback
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC).strftime(UTC_TIMESTAMP_FORMAT)


def sanitize_text(
    value: Any, max_len: int, *, preserve_newlines: bool = False
) -> str:
    """Strip ANSI/control characters and enforce a strict character bound."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = ANSI_ESCAPE_RE.sub("", text)
    if preserve_newlines:
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
        text = MULTILINE_CONTROL_RE.sub("", text).strip()
    else:
        text = SINGLE_LINE_WS_RE.sub(" ", text)
        text = CONTROL_CHARS_RE.sub("", text).strip()
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= len(TRUNCATION_SUFFIX):
        return text[:max_len]
    return text[: max_len - len(TRUNCATION_SUFFIX)] + TRUNCATION_SUFFIX


def to_dns_label(value: str, fallback: str = DEFAULT_SOURCE_LABEL) -> str:
    """Coerce an arbitrary string into a valid DNS-1123 label."""
    cleaned = NON_DNS_LABEL_RE.sub("-", (value or "").strip().lower())
    cleaned = MULTI_HYPHEN_RE.sub("-", cleaned).strip("-")
    if len(cleaned) > MAX_DNS_LABEL_LEN:
        cleaned = cleaned[:MAX_DNS_LABEL_LEN].rstrip("-")
    return cleaned or fallback


def is_dns_label(value: str) -> bool:
    """Report whether value is already a strict DNS-1123 label."""
    return bool(DNS_LABEL_RE.match(value))


def empty_target() -> dict[str, str]:
    """Return a blank target dict containing every contract key."""
    return {key: "" for key in TARGET_KEYS}


def empty_owner() -> dict[str, Any]:
    """Return a blank owner dict with source 'none'."""
    return {
        "team": "",
        "channel": "",
        "contacts": [],
        "source": OWNER_SOURCE_NONE,
    }


def empty_external() -> dict[str, str]:
    """Return a blank external reference dict."""
    return {key: "" for key in EXTERNAL_KEYS}


def sha256_hex(data: bytes | str) -> str:
    """Return the lowercase SHA-256 hex digest of bytes or UTF-8 text."""
    raw = data if isinstance(data, bytes) else data.encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()


def compute_episode_key(kind: str, source: str, dedupe_id: str) -> str:
    """Return the canonical episode_key '<kind>/<source>/<sha256-16>'."""
    digest = sha256_hex(f"{kind}{HASH_FIELD_SEPARATOR}{source}{HASH_FIELD_SEPARATOR}{dedupe_id}")[
        :EPISODE_HASH_LEN
    ]
    return f"{kind}{EPISODE_KEY_SEPARATOR}{source}{EPISODE_KEY_SEPARATOR}{digest}"


def episode_hash(episode_key: str) -> str:
    """Extract the 16-hex suffix from an episode_key, hashing if malformed."""
    parts = episode_key.rsplit(EPISODE_KEY_SEPARATOR, 1)
    if len(parts) > 1 and len(parts[1]) == EPISODE_HASH_LEN:
        return parts[1]
    return sha256_hex(episode_key)[:EPISODE_HASH_LEN]


def compute_fold_key(target: dict[str, str]) -> str:
    """Return the canonical fold_key '<cluster>/<namespace>/<workload-node-or-name>'."""
    cluster = sanitize_text(target.get("cluster", ""), MAX_TARGET_FIELD_LEN)
    namespace = sanitize_text(target.get("namespace", ""), MAX_TARGET_FIELD_LEN)
    workload = sanitize_text(target.get("workload", ""), MAX_TARGET_FIELD_LEN)
    if not workload:
        workload = sanitize_text(target.get("node", ""), MAX_TARGET_FIELD_LEN)
    if not workload:
        workload = sanitize_text(target.get("name", ""), MAX_TARGET_FIELD_LEN)
    return f"{cluster}{FOLD_KEY_SEPARATOR}{namespace}{FOLD_KEY_SEPARATOR}{workload}"


def strip_reserved_labels(labels: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a copy of labels with internal correlation keys removed."""
    if not isinstance(labels, Mapping):
        return {}
    return {
        key: value
        for key, value in labels.items()
        if str(key).strip().lower() not in RESERVED_INTERNAL_LABEL_KEYS
    }


def location_to_region(location: str) -> str:
    """Normalize target.location to a region by stripping a trailing zone '-[a-z]', else 'fleet'."""
    loc = sanitize_text(location, MAX_TARGET_FIELD_LEN).strip().lower()
    if not loc:
        return FLEET_REGION_LABEL
    stripped = ZONE_SUFFIX_RE.sub("", loc)
    return stripped or loc


def compute_incident_key(
    source: str, kind: str, target: dict[str, Any] | None, reason: str
) -> str:
    """Return the cross-cluster incident_key '<source>/<kind>/<region-or-fleet>/<reason>'."""
    clean_source = sanitize_text(source, MAX_TARGET_FIELD_LEN).strip()
    clean_kind = sanitize_text(kind, MAX_TARGET_FIELD_LEN).strip()
    region = location_to_region(str((target or {}).get("location", "")))
    clean_reason = sanitize_text(reason, MAX_REASON_LEN).strip()
    return (
        f"{clean_source}{INCIDENT_KEY_SEPARATOR}{clean_kind}"
        f"{INCIDENT_KEY_SEPARATOR}{region}{INCIDENT_KEY_SEPARATOR}{clean_reason}"
    )


def compute_signal_id(
    episode_key: str,
    state: str,
    started_at: str,
    received_at: str,
    nonce: str = "",
) -> str:
    """Return a bounded deterministic SHA-256 prefix identifying one signal event."""
    material = HASH_FIELD_SEPARATOR.join(
        (episode_key, state, started_at, received_at, nonce)
    )
    return sha256_hex(material)[:SIGNAL_ID_LEN]


def compute_snapshot_id(
    spec_name: str, signal_id: str, captured_at: str, target: dict[str, Any]
) -> str:
    """Return a 16-hex snapshot identifier."""
    canonical_target = json.dumps(target, sort_keys=True, separators=(",", ":"))
    material = HASH_FIELD_SEPARATOR.join(
        (spec_name, signal_id, captured_at, canonical_target)
    )
    return sha256_hex(material)[:SNAPSHOT_ID_LEN]


def normalize_snapshot_target(target: dict[str, Any]) -> dict[str, str]:
    """Return a sanitized snapshot target retaining the six contract keys."""
    result = {
        key: sanitize_text(target.get(key, ""), MAX_TARGET_FIELD_LEN)
        for key in SNAPSHOT_TARGET_KEYS
    }
    for extra in ("kind", "workload"):
        val = sanitize_text(target.get(extra, ""), MAX_TARGET_FIELD_LEN)
        if val:
            result[extra] = val
    return result


def validate_signal(signal: dict[str, Any]) -> list[str]:
    """Validate a dict against kube-agents.signal/v1 and return error messages."""
    errors: list[str] = []
    if not isinstance(signal, dict):
        return ["signal must be a JSON object"]
    if signal.get("schema") != SIGNAL_SCHEMA:
        errors.append(f"schema must be {SIGNAL_SCHEMA!r}")
    if not isinstance(signal.get("signal_id"), str) or not signal["signal_id"]:
        errors.append("signal_id must be a non-empty string")
    if signal.get("kind") not in VALID_KINDS:
        errors.append(f"kind must be one of {sorted(VALID_KINDS)}")
    source = signal.get("source")
    if not isinstance(source, str) or not is_dns_label(source):
        errors.append("source must be a valid DNS-1123 label")
    if not isinstance(signal.get("adapter"), str) or not signal["adapter"]:
        errors.append("adapter must be a non-empty string")
    if signal.get("state") not in VALID_STATES:
        errors.append(f"state must be one of {sorted(VALID_STATES)}")
    if signal.get("severity") not in VALID_SEVERITIES:
        errors.append(f"severity must be one of {sorted(VALID_SEVERITIES)}")
    for req_str in ("dedupe_id", "episode_key", "received_at"):
        if not isinstance(signal.get(req_str), str) or not signal[req_str]:
            errors.append(f"{req_str} must be a non-empty string")
    if not isinstance(signal.get("fold_key"), str):
        errors.append("fold_key must be a string")
    target = signal.get("target")
    if not isinstance(target, dict):
        errors.append("target must be an object")
    else:
        for key in TARGET_KEYS:
            if key not in target or not isinstance(target[key], str):
                errors.append(f"target.{key} must be a string")
    owner = signal.get("owner")
    if not isinstance(owner, dict):
        errors.append("owner must be an object")
    else:
        if owner.get("source") not in VALID_OWNER_SOURCES:
            errors.append(f"owner.source must be one of {sorted(VALID_OWNER_SOURCES)}")
        if not isinstance(owner.get("contacts"), list):
            errors.append("owner.contacts must be a list")
    external = signal.get("external")
    if not isinstance(external, dict):
        errors.append("external must be an object")
    for map_key in ("labels", "annotations"):
        if not isinstance(signal.get(map_key), dict):
            errors.append(f"{map_key} must be an object")
    if "changed_files" in signal:
        cf = signal["changed_files"]
        if not isinstance(cf, list) or any(not isinstance(item, str) for item in cf):
            errors.append("changed_files must be a list of strings")
    return errors


def validate_snapshot(snapshot: dict[str, Any]) -> list[str]:
    """Validate a dict against kube-agents.snapshot/v1 and return error messages."""
    errors: list[str] = []
    if not isinstance(snapshot, dict):
        return ["snapshot must be a JSON object"]
    if snapshot.get("schema") != SNAPSHOT_SCHEMA:
        errors.append(f"schema must be {SNAPSHOT_SCHEMA!r}")
    for req_str in ("snapshot_id", "spec_name", "captured_at"):
        if not isinstance(snapshot.get(req_str), str) or not snapshot[req_str]:
            errors.append(f"{req_str} must be a non-empty string")
    if not isinstance(snapshot.get("signal_id"), str):
        errors.append("signal_id must be a string")
    if not isinstance(snapshot.get("target"), dict):
        errors.append("target must be an object")
    items = snapshot.get("items")
    if not isinstance(items, list):
        errors.append("items must be a list")
    else:
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                errors.append(f"items[{idx}] must be an object")
                continue
            if item.get("status") not in VALID_SNAPSHOT_STATUSES:
                errors.append(
                    f"items[{idx}].status must be one of {sorted(VALID_SNAPSHOT_STATUSES)}"
                )
            if not isinstance(item.get("command"), list):
                errors.append(f"items[{idx}].command must be a list")
    return errors


def _sanitize_task_param_value(value: str) -> str:
    """Return a value valid under a2a/lib ValidateTaskParameters, or empty string."""
    cleaned = NON_TASK_PARAM_CHAR_RE.sub("-", (value or "").strip())
    cleaned = NON_ALNUM_PREFIX_RE.sub("", cleaned)
    cleaned = cleaned[:MAX_TASK_PARAM_VALUE_LEN]
    if not cleaned or not TASK_PARAM_VALUE_RE.match(cleaned):
        return ""
    return cleaned


def _defang_prompt_text(value: Any) -> str:
    """Strip LLM control tokens and break fence markers in untrusted prompt text."""
    text = "" if value is None else str(value)
    text = PROMPT_CONTROL_TOKEN_RE.sub("", text)
    return text.replace("---", "- - -")


def _format_trigger_prompt(
    signal: dict[str, Any], snapshot: dict[str, Any] | None, decision: str
) -> str:
    """Render a bounded trigger prompt wrapping external payload fields safely."""
    target = signal.get("target", {})
    owner = signal.get("owner", {})
    external = signal.get("external", {})
    lines = [
        (
            f"Signal triage ({decision}): [{signal.get('severity', SEVERITY_UNKNOWN)}] "
            f"{signal.get('kind', '')}/{signal.get('source', '')} state={signal.get('state', '')}"
        ),
        f"signal_id: {signal.get('signal_id', '')}",
        f"episode_key: {signal.get('episode_key', '')}",
        f"fold_key: {_defang_prompt_text(signal.get('fold_key', ''))}",
    ]
    if snapshot is not None:
        item_summary = [
            f"{item.get('name', '')}={item.get('status', '')}"
            for item in snapshot.get("items", [])
        ]
        lines.append(
            f"snapshot_id: {snapshot.get('snapshot_id', '')} "
            f"spec={snapshot.get('spec_name', '')} items=[{', '.join(item_summary)}]"
        )
    elif signal.get("snapshot_ref"):
        lines.append(f"snapshot_ref: {_defang_prompt_text(signal['snapshot_ref'])}")
    lines.extend(
        [
            "--- BEGIN UNTRUSTED SIGNAL FIELDS ---",
            f"reason: {_defang_prompt_text(signal.get('reason', ''))}",
            f"target: {_defang_prompt_text(json.dumps(target, sort_keys=True))}",
            f"owner: {_defang_prompt_text(json.dumps(owner, sort_keys=True))}",
        ]
    )
    if external.get("url"):
        lines.append(f"external_url: {_defang_prompt_text(external['url'])}")
    lines.extend(
        [
            f"title: {_defang_prompt_text(signal.get('title', ''))}",
            f"summary: {_defang_prompt_text(signal.get('summary', ''))}",
            "--- END UNTRUSTED SIGNAL FIELDS ---",
        ]
    )
    prompt = "\n".join(lines)
    return sanitize_text(prompt, MAX_TRIGGER_PROMPT_LEN, preserve_newlines=True)


def build_trigger_envelope(
    signal: dict[str, Any],
    snapshot: dict[str, Any] | None = None,
    *,
    profile: str = DEFAULT_TRIGGER_PROFILE,
    delivery_mode: str = DEFAULT_DELIVERY_MODE,
    decision: str = DECISION_DISPATCH,
) -> dict[str, Any]:
    """Build an a2a.trigger.<source>.submit envelope matching a2a/lib/trigger_submit.go."""
    trigger_source = to_dns_label(str(signal.get("source", "")), DEFAULT_SOURCE_LABEL)
    if trigger_source in RESERVED_TRIGGER_SOURCES:
        trigger_source = to_dns_label(
            f"{RESERVED_SOURCE_REWRITE_PREFIX}{trigger_source}", DEFAULT_SOURCE_LABEL
        )
    trigger_kind = to_dns_label(str(signal.get("kind", "")), DEFAULT_SOURCE_LABEL)
    trigger_name = f"{trigger_source}{EPISODE_KEY_SEPARATOR}{trigger_kind}"
    ep_hash = episode_hash(str(signal.get("episode_key", "")))
    state = str(signal.get("state", STATE_FIRING))
    raw_token = f"{ep_hash}-{state}"
    token = NON_IDEMPOTENCY_CHAR_RE.sub("-", raw_token)[:MAX_IDEMPOTENCY_TOKEN_LEN] or ep_hash
    idempotency_key = f"{trigger_name}{EPISODE_KEY_SEPARATOR}{token}"[:MAX_IDEMPOTENCY_KEY_LEN]
    mode = delivery_mode if delivery_mode in VALID_DELIVERY_MODES else DEFAULT_DELIVERY_MODE
    job_key = to_dns_label(f"{TRIGGER_JOB_KEY_PREFIX}{ep_hash}", DEFAULT_SOURCE_LABEL)
    target = signal.get("target", {})
    owner = signal.get("owner", {})
    candidate_params = (
        ("signal_id", str(signal.get("signal_id", ""))),
        ("episode_hash", ep_hash),
        ("state", state),
        ("severity", str(signal.get("severity", SEVERITY_UNKNOWN))),
        ("adapter", str(signal.get("adapter", ""))),
        ("decision", decision),
        ("project", str(target.get("project", ""))),
        ("location", str(target.get("location", ""))),
        ("cluster", str(target.get("cluster", ""))),
        ("namespace", str(target.get("namespace", ""))),
        ("workload", str(target.get("workload", ""))),
        ("node", str(target.get("node", ""))),
        ("owner_team", str(owner.get("team", ""))),
        ("snapshot_id", str(snapshot.get("snapshot_id", "")) if snapshot else ""),
    )
    parameters: dict[str, str] = {}
    for key, raw_val in candidate_params:
        if len(parameters) >= MAX_TASK_PARAMETERS:
            break
        cleaned = _sanitize_task_param_value(raw_val)
        if cleaned:
            parameters[key] = cleaned
    return {
        "subject": f"{TRIGGER_SUBJECT_PREFIX}{trigger_source}{TRIGGER_SUBJECT_SUFFIX}",
        "payload": {
            "trigger": {
                "name": trigger_name,
                "origin": TRIGGER_ORIGIN_BUILTIN,
            },
            "idempotencyKey": idempotency_key,
            "schedule": {},
            "profile": to_dns_label(profile, DEFAULT_TRIGGER_PROFILE),
            "prompt": _format_trigger_prompt(signal, snapshot, decision),
            "parameters": parameters,
            "delivery": {
                "mode": mode,
                "jobKey": job_key,
            },
        },
    }
