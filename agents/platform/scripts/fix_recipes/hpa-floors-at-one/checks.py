"""Live namespace safety checks for `hpa-floors-at-one`. Stdlib only."""

from __future__ import annotations

from typing import Any

from agentic.verify.declarative_recipe import (
    UNKNOWN,
    check_result,
    find_named_item,
    in_audit_scope,
    is_strict_int,
    make_live_checks,
    rollout_settled,
)

read_kinds = "horizontalpodautoscalers,deployments,statefulsets"
CHECK_EXISTS = "hpa-exists"
CHECK_MAX = "max-replicas-supports-floor"
CHECK_TARGET = "target-workload-ready"
CHECK_NAMES = (CHECK_EXISTS, CHECK_MAX, CHECK_TARGET)
DEFAULT_TARGET_FLOOR = 2


def _evaluate(change: Any, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    name = str(getattr(change, "name", "") or "")
    hpa = find_named_item(items, "HorizontalPodAutoscaler", name)
    if hpa is None or not in_audit_scope(hpa, check_replicas=False):
        return [check_result(c, False, f"HorizontalPodAutoscaler/{name} is missing or out of scope", UNKNOWN) for c in CHECK_NAMES]
    spec = hpa.get("spec") or {}
    values = getattr(change, "values", {}) or {}
    desired = values.get("spec.minReplicas", DEFAULT_TARGET_FLOOR)
    floor = int(desired) if is_strict_int(desired) else DEFAULT_TARGET_FLOOR
    max_rep = spec.get("maxReplicas")
    max_ok = is_strict_int(max_rep) and max_rep >= floor
    ref = spec.get("scaleTargetRef") or {}
    target = find_named_item(items, str(ref.get("kind") or ""), str(ref.get("name") or ""))
    if target is None:
        target_res = check_result(CHECK_TARGET, False, "scaleTargetRef workload not found", UNKNOWN)
    else:
        settled, msg = rollout_settled(target)
        target_res = check_result(CHECK_TARGET, settled, msg)
    return [
        check_result(CHECK_EXISTS, True, f"HorizontalPodAutoscaler/{name} is present"),
        check_result(CHECK_MAX, max_ok, f"maxReplicas={max_rep}, desired minReplicas={floor}"),
        target_res,
    ]


_LIVE_CHECKS = make_live_checks(CHECK_NAMES, _evaluate)
unanswered = _LIVE_CHECKS[0]
checks = _LIVE_CHECKS[1]
