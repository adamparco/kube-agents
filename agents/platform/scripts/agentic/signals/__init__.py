"""Universal signal and flight-recorder fabric (Primitive P1)."""

from __future__ import annotations

from agentic.signals.adapters import (
    AdapterError,
    list_adapters,
    load_adapter,
    normalize_payload,
    select_snapshot_spec,
)
from agentic.signals.recorder import (
    SnapshotError,
    capture_snapshot,
    list_snapshots,
    load_snapshot_spec,
    validate_command,
)
from agentic.signals.routing import load_routing_config, resolve_owner
from agentic.signals.schema import (
    SIGNAL_SCHEMA,
    SNAPSHOT_SCHEMA,
    build_trigger_envelope,
    validate_signal,
    validate_snapshot,
)
from agentic.signals.server import (
    BoundedThreadingHTTPServer,
    ServerConfig,
    ServerConfigError,
    SignalProcessor,
    SourceConfig,
    create_server,
    load_server_config,
    verify_request_auth,
)
from agentic.signals.storm import StormConfig, StormController, StormDecision

__all__ = [
    "SIGNAL_SCHEMA",
    "SNAPSHOT_SCHEMA",
    "AdapterError",
    "BoundedThreadingHTTPServer",
    "ServerConfig",
    "ServerConfigError",
    "SignalProcessor",
    "SnapshotError",
    "SourceConfig",
    "StormConfig",
    "StormController",
    "StormDecision",
    "build_trigger_envelope",
    "capture_snapshot",
    "create_server",
    "list_adapters",
    "list_snapshots",
    "load_adapter",
    "load_routing_config",
    "load_server_config",
    "load_snapshot_spec",
    "normalize_payload",
    "resolve_owner",
    "select_snapshot_spec",
    "validate_command",
    "validate_signal",
    "validate_snapshot",
    "verify_request_auth",
]
