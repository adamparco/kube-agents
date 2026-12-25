"""Contract schema, loading, and verdict math for `kube-agents.verify/v1`."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

SCHEMA_VERSION = "kube-agents.verify/v1"
CAPABILITY_SCHEMA_VERSION = "kube-agents.capability/v1"

MODE_PRE_PR = "pre-pr"
MODE_POST_MERGE = "post-merge"
MODE_PREFLIGHT = "preflight"
VALID_MODES = (MODE_PRE_PR, MODE_POST_MERGE, MODE_PREFLIGHT)

VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
VERDICT_UNKNOWN = "unknown"
VALID_VERDICTS = (VERDICT_PASS, VERDICT_FAIL, VERDICT_UNKNOWN)

RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"
RISK_CRITICAL = "critical"
RISK_UNKNOWN = "unknown"
VALID_RISK_LEVELS = (RISK_LOW, RISK_MEDIUM, RISK_HIGH, RISK_CRITICAL, RISK_UNKNOWN)

DISRUPTION_IN_PLACE = "in-place"
DISRUPTION_DRAIN = "drain"
DISRUPTION_NODE_RECREATE = "node-recreate"
DISRUPTION_FORCES_NEW = "forces-new"
DISRUPTION_UNKNOWN = "unknown"
VALID_DISRUPTIONS = (
    DISRUPTION_IN_PLACE,
    DISRUPTION_DRAIN,
    DISRUPTION_NODE_RECREATE,
    DISRUPTION_FORCES_NEW,
    DISRUPTION_UNKNOWN,
)

DISRUPTION_RANK = {
    DISRUPTION_IN_PLACE: 0,
    DISRUPTION_DRAIN: 1,
    DISRUPTION_UNKNOWN: 2,
    DISRUPTION_NODE_RECREATE: 3,
    DISRUPTION_FORCES_NEW: 4,
}

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INVALID = 2
EXIT_UNKNOWN = 3

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
MAX_CONTRACT_BYTES = 256 * 1024

CAPABILITY_MODE_ADVISORY = "advisory"
CAPABILITY_MODE_AUTOMERGE = "automerge-eligible"
CAPABILITY_MODE_MAP = {
    CAPABILITY_MODE_ADVISORY: MODE_PREFLIGHT,
    MODE_PRE_PR: MODE_PRE_PR,
    CAPABILITY_MODE_AUTOMERGE: MODE_PRE_PR,
    MODE_POST_MERGE: MODE_POST_MERGE,
    MODE_PREFLIGHT: MODE_PREFLIGHT,
}


class ContractError(ValueError):
    """Raised when a verification contract cannot be parsed or is malformed."""


def utc_now_iso() -> str:
    """Return the current UTC timestamp formatted to whole seconds."""
    return datetime.now(timezone.utc).strftime(TIMESTAMP_FORMAT)


def combine_disruption(first: str, second: str) -> str:
    """Combine two disruption classifications without masking worse outcomes.

    Order: in-place < drain < unknown < node-recreate < forces-new.
    """
    rank_first = DISRUPTION_RANK.get(first, DISRUPTION_RANK[DISRUPTION_UNKNOWN])
    rank_second = DISRUPTION_RANK.get(second, DISRUPTION_RANK[DISRUPTION_UNKNOWN])
    if rank_second > rank_first:
        return second if second in DISRUPTION_RANK else DISRUPTION_UNKNOWN
    return first if first in DISRUPTION_RANK else DISRUPTION_UNKNOWN


@dataclass(frozen=True)
class AssertionResult:
    """One evaluated invariant assertion."""

    name: str
    status: str
    detail: str
    evidence: str = ""

    def __post_init__(self) -> None:
        if self.status not in VALID_VERDICTS:
            raise ValueError(f"invalid assertion status: {self.status!r}")

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class RiskSummary:
    """Summary risk and disruption block embedded in `kube-agents.verify/v1`."""

    level: str = RISK_UNKNOWN
    supported: bool = False
    disruption: str = DISRUPTION_UNKNOWN
    reasons: tuple[str, ...] = ()
    # For Markdown only. The same explanation travels in v1's reasons; keep a
    # typed copy so untrusted render errors cannot impersonate the diagnosis.
    runtime_detail: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.level not in VALID_RISK_LEVELS:
            raise ValueError(f"invalid risk level: {self.level!r}")
        if self.disruption not in VALID_DISRUPTIONS:
            raise ValueError(f"invalid disruption level: {self.disruption!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "supported": self.supported,
            "disruption": self.disruption,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class VerifyResult:
    """Top-level `kube-agents.verify/v1` payload."""

    mode: str
    verdict: str
    risk: RiskSummary
    rendered_formats: tuple[str, ...] = ()
    assertions: tuple[AssertionResult, ...] = ()
    automerge_eligible: bool = False
    blockers: tuple[str, ...] = ()
    verified_at: str = field(default_factory=utc_now_iso)
    schema: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(f"invalid verify mode: {self.mode!r}")
        if self.verdict not in VALID_VERDICTS:
            raise ValueError(f"invalid verify verdict: {self.verdict!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "verified_at": self.verified_at,
            "mode": self.mode,
            "verdict": self.verdict,
            "risk": self.risk.to_dict(),
            "rendered_formats": list(self.rendered_formats),
            "assertions": [item.to_dict() for item in self.assertions],
            "automerge_eligible": self.automerge_eligible,
            "blockers": list(self.blockers),
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


def compute_verdict(
    assertions: Sequence[AssertionResult],
    *,
    allow_empty: bool = False,
    rendered_unknown: bool = False,
) -> str:
    """Compute overall verdict. `unknown` never counts as `pass`."""
    if any(item.status == VERDICT_FAIL for item in assertions):
        return VERDICT_FAIL
    if rendered_unknown or any(item.status == VERDICT_UNKNOWN for item in assertions):
        return VERDICT_UNKNOWN
    if not assertions and not allow_empty:
        return VERDICT_UNKNOWN
    return VERDICT_PASS


def exit_code_for_verdict(verdict: str) -> int:
    """Map verdict string to CLI exit code (`0` pass, `1` fail, `3` unknown)."""
    if verdict == VERDICT_PASS:
        return EXIT_PASS
    if verdict == VERDICT_FAIL:
        return EXIT_FAIL
    return EXIT_UNKNOWN


def normalize_contract(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize either a standalone verify contract or a `capability.yaml` mapping."""
    if not isinstance(raw, Mapping):
        raise ContractError("contract must be a YAML or JSON mapping")
    schema = str(raw.get("schema") or "")
    source: Mapping[str, Any] = raw
    verification_mode = str(raw.get("mode") or MODE_PRE_PR)
    if schema == CAPABILITY_SCHEMA_VERSION or (isinstance(raw.get("verification"), Mapping) and "invariants" not in raw):
        verification = raw.get("verification")
        if not isinstance(verification, Mapping):
            raise ContractError("capability contract is missing a `verification` mapping")
        source = verification
        verification_mode = str(verification.get("mode") or MODE_PRE_PR)

    mode = CAPABILITY_MODE_MAP.get(verification_mode, verification_mode)
    if mode not in VALID_MODES:
        raise ContractError(f"unsupported verification mode: {verification_mode!r}")

    invariants = source.get("invariants")
    if invariants is None:
        invariants = source.get("assertions", [])
    if not isinstance(invariants, list):
        raise ContractError("contract `invariants` must be a list")

    allow_empty = bool(source.get("allow_empty", False))
    require_receipts = bool(source.get("require_receipts", False))
    automerge_opt_in = bool(
        source.get("automerge_eligible", False) or verification_mode == CAPABILITY_MODE_AUTOMERGE
    )
    max_risk = str(source.get("max_risk") or RISK_LOW).strip().lower()
    if max_risk not in (RISK_LOW, RISK_MEDIUM):
        raise ContractError(f"contract `max_risk` must be {RISK_LOW!r} or {RISK_MEDIUM!r}")

    return {
        "name": str(raw.get("name") or ""),
        "mode": mode,
        "allow_empty": allow_empty,
        "require_receipts": require_receipts,
        "automerge_opt_in": automerge_opt_in,
        "max_risk": max_risk,
        "invariants": list(invariants),
    }


def load_contract(path: str | Path) -> dict[str, Any]:
    """Read and normalize a YAML/JSON contract file from disk."""
    target = Path(path)
    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        raise ContractError(f"could not read contract {target}: {exc}") from exc
    if len(raw_bytes) > MAX_CONTRACT_BYTES:
        raise ContractError(f"contract {target} exceeds {MAX_CONTRACT_BYTES} bytes")
    try:
        text = raw_bytes.decode("utf-8")
        parsed = yaml.safe_load(text)
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ContractError(f"could not parse contract {target}: {exc}") from exc
    if parsed is None:
        raise ContractError(f"contract {target} is empty")
    return normalize_contract(parsed)


def validate_result(payload: Mapping[str, Any]) -> list[str]:
    """Return schema validation errors for a `kube-agents.verify/v1` dict."""
    errors: list[str] = []
    if payload.get("schema") != SCHEMA_VERSION:
        errors.append(f"schema must be {SCHEMA_VERSION!r}")
    if payload.get("mode") not in VALID_MODES:
        errors.append(f"mode must be one of {VALID_MODES}")
    if payload.get("verdict") not in VALID_VERDICTS:
        errors.append(f"verdict must be one of {VALID_VERDICTS}")
    if not isinstance(payload.get("verified_at"), str) or not payload["verified_at"]:
        errors.append("verified_at must be a non-empty string")
    risk = payload.get("risk")
    if not isinstance(risk, Mapping):
        errors.append("risk must be an object")
    else:
        if risk.get("level") not in VALID_RISK_LEVELS:
            errors.append("risk.level is invalid")
        if not isinstance(risk.get("supported"), bool):
            errors.append("risk.supported must be bool")
        if risk.get("disruption") not in VALID_DISRUPTIONS:
            errors.append("risk.disruption is invalid")
        if not isinstance(risk.get("reasons"), list):
            errors.append("risk.reasons must be a list")
    if not isinstance(payload.get("rendered_formats"), list):
        errors.append("rendered_formats must be a list")
    assertions = payload.get("assertions")
    if not isinstance(assertions, list):
        errors.append("assertions must be a list")
    else:
        for idx, item in enumerate(assertions):
            if not isinstance(item, Mapping):
                errors.append(f"assertions[{idx}] must be an object")
                continue
            if item.get("status") not in VALID_VERDICTS:
                errors.append(f"assertions[{idx}].status is invalid")
            if not isinstance(item.get("name"), str) or not item["name"]:
                errors.append(f"assertions[{idx}].name must be non-empty str")
    if not isinstance(payload.get("automerge_eligible"), bool):
        errors.append("automerge_eligible must be bool")
    if not isinstance(payload.get("blockers"), list):
        errors.append("blockers must be a list")
    if payload.get("verdict") == VERDICT_PASS and isinstance(assertions, list):
        if any(isinstance(a, Mapping) and a.get("status") != VERDICT_PASS for a in assertions):
            errors.append("verdict is pass despite non-pass assertion")
    return errors
