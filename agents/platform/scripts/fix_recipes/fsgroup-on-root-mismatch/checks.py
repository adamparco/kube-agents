"""Live namespace safety checks for `fsgroup-on-root-mismatch`. Stdlib only."""

from __future__ import annotations

from typing import Any

from agentic.verify.declarative_recipe import (
    UNKNOWN,
    check_result,
    find_named_item,
    in_audit_scope,
    make_live_checks,
    rollout_settled,
)

read_kinds = "deployments"
CHECK_EXISTS = "deployment-exists"
CHECK_SCOPE = "in-scope"
CHECK_ROLLOUT = "rollout-settled"
CHECK_NAMES = (CHECK_EXISTS, CHECK_SCOPE, CHECK_ROLLOUT)


def _evaluate(change: Any, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    name = str(getattr(change, "name", "") or "")
    dep = find_named_item(items, "Deployment", name)
    if dep is None:
        return [check_result(c, False, f"Deployment/{name} was not found", UNKNOWN) for c in CHECK_NAMES]
    scoped = in_audit_scope(dep)
    if not scoped:
        return [
            check_result(CHECK_EXISTS, True, f"Deployment/{name} is present"),
            check_result(CHECK_SCOPE, False, f"Deployment/{name} is outside audit scope", UNKNOWN),
            check_result(CHECK_ROLLOUT, False, "skipped because workload is out of scope", UNKNOWN),
        ]
    settled, msg = rollout_settled(dep)
    return [
        check_result(CHECK_EXISTS, True, f"Deployment/{name} is present"),
        check_result(CHECK_SCOPE, True, f"Deployment/{name} is in scope"),
        check_result(CHECK_ROLLOUT, settled, msg),
    ]


_LIVE_CHECKS = make_live_checks(CHECK_NAMES, _evaluate)
unanswered = _LIVE_CHECKS[0]
checks = _LIVE_CHECKS[1]
