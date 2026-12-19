"""Universal verification gate, autonomy state, and kill switch (`kube-agents.verify/v1`).

This initializer stays strictly stdlib-only and loads submodules lazily so
lightweight callers (such as `fix_recipes/<kind>/fix.py` inside the credential
proxy) can import `agentic.verify.declarative_recipe` without PyYAML or
`requests`.
"""

from __future__ import annotations

import importlib
from types import ModuleType

SCHEMA_VERSION = "kube-agents.verify/v1"

VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
VERDICT_UNKNOWN = "unknown"

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INVALID = 2
EXIT_UNKNOWN = 3

_LAZY_SUBMODULES = frozenset({
    "autonomy",
    "cli",
    "contract",
    "declarative_recipe",
    "gate",
    "invariants",
    "killswitch",
    "render",
})

__all__ = [
    "EXIT_FAIL",
    "EXIT_INVALID",
    "EXIT_PASS",
    "EXIT_UNKNOWN",
    "SCHEMA_VERSION",
    "VERDICT_FAIL",
    "VERDICT_PASS",
    "VERDICT_UNKNOWN",
]


def __getattr__(name: str) -> ModuleType:
    if name in _LAZY_SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
