"""Generalized read-only Fleet Query and Sense Layer (`kube-agents.fleet-query/v1`)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

FLEET_QUERY_SCHEMA = "kube-agents.fleet-query/v1"
ANALYSIS_SCHEMA = "kube-agents.analysis/v1"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_INVALID_ARGS = 2
EXIT_POLICY_REFUSED = 3

ISO_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
JSON_COMPACT_SEPARATORS = (",", ":")
UTF8_ENCODING = "utf-8"
DEFAULT_SUBPROCESS_TIMEOUT_SECONDS = 30.0
DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0
MILLISECONDS_PER_SECOND = 1000.0
MAX_ERROR_TEXT_CHARS = 1000


class FleetQueryError(RuntimeError):
    """Base runtime error for fleet_query operations."""

    def __init__(self, message: str, *, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.payload = payload


class InvalidQueryError(FleetQueryError):
    """Raised when CLI arguments, query syntax, or inputs are invalid (exit 2)."""


class PolicyRefusedError(FleetQueryError):
    """Raised when a read-only or allowlist policy refuses a request (exit 3)."""

    def __init__(
        self,
        message: str,
        *,
        rule_id: str = "",
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, payload=payload)
        self.rule_id = rule_id


@dataclass(frozen=True)
class CommandReceipt:
    """Immutable audit receipt for one read-only command or HTTP call."""

    command: str
    exit_code: int
    stdout_sha256: str
    duration_ms: int
    timestamp: str = ""

    @classmethod
    def capture(
        cls, *, command: str, exit_code: int, output: bytes | None, duration_ms: int
    ) -> CommandReceipt:
        """Stamp a live read, never a cache load or a rendered summary.

        A failed runner can return a timeout prefix, a broker-cut payload or
        a synthetic empty buffer on launch failure. None proves complete output.
        """
        stamp = utc_now_iso()
        digest = sha256_hex(output) if exit_code == EXIT_OK and output is not None else ""
        return cls(command, exit_code, digest, duration_ms, stamp)

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "exit_code": self.exit_code,
            "stdout_sha256": self.stdout_sha256,
            "duration_ms": self.duration_ms,
            "timestamp": self.timestamp,
        }


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 `Z` format."""
    return datetime.now(timezone.utc).strftime(ISO_UTC_FORMAT)


def sha256_hex(data: bytes) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of *data*."""
    return hashlib.sha256(data).hexdigest()


def canonical_json(value: Any) -> str:
    """Serialize *value* deterministically for hashing and cache keys."""
    return json.dumps(value, sort_keys=True, separators=JSON_COMPACT_SEPARATORS, default=str)


def truncate_text(text: str, limit: int = MAX_ERROR_TEXT_CHARS) -> str:
    """Return *text* stripped and truncated to *limit* characters."""
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "..."


from .analyzer import parse_k8s_qty, percentile, run_analysis, validate_code_ast  # noqa: E402
from .cache import FileTTLCache  # noqa: E402
from .cli import main  # noqa: E402
from .discovery import (  # noqa: E402
    ClusterTarget,
    discover_gcloud_clusters,
    discover_kubeconfig_contexts,
    resolve_targets,
)
from .gcp import query_gcp  # noqa: E402
from .k8s import query_k8s  # noqa: E402
from .knowledge import query_knowledge  # noqa: E402
from .pricing import (  # noqa: E402
    calculate_extended_channel_surcharge,
    estimate_price,
    pad_autopilot_ratio,
)

__all__ = [
    "ANALYSIS_SCHEMA",
    "ClusterTarget",
    "CommandReceipt",
    "EXIT_ERROR",
    "EXIT_INVALID_ARGS",
    "EXIT_OK",
    "EXIT_POLICY_REFUSED",
    "FLEET_QUERY_SCHEMA",
    "FileTTLCache",
    "FleetQueryError",
    "InvalidQueryError",
    "PolicyRefusedError",
    "calculate_extended_channel_surcharge",
    "canonical_json",
    "discover_gcloud_clusters",
    "discover_kubeconfig_contexts",
    "estimate_price",
    "main",
    "pad_autopilot_ratio",
    "parse_k8s_qty",
    "percentile",
    "query_gcp",
    "query_k8s",
    "query_knowledge",
    "resolve_targets",
    "run_analysis",
    "sha256_hex",
    "truncate_text",
    "utc_now_iso",
    "validate_code_ast",
]
