"""Live namespace safety checks for `blocking-pdb`. Stdlib only."""

from __future__ import annotations

import math
from typing import Any

from agentic.verify.declarative_recipe import (
    MAX_PERCENT,
    UNKNOWN,
    check_result,
    find_named_item,
    in_audit_scope,
    is_strict_int,
    make_live_checks,
    parse_percent,
    rollout_settled,
)

read_kinds = "poddisruptionbudgets,deployments,statefulsets"
CHECK_EXISTS = "pdb-exists"
CHECK_ALLOWS = "budget-allows-eviction"
CHECK_WORKLOAD = "target-workload-healthy"
CHECK_NAMES = (CHECK_EXISTS, CHECK_ALLOWS, CHECK_WORKLOAD)
MIN_MULTI_REPLICA = 2


def _selector_hits(selector: dict[str, Any], labels: dict[str, Any]) -> bool:
    match_labels = selector.get("matchLabels") or {}
    return bool(match_labels) and all(labels.get(k) == v for k, v in match_labels.items())


def _evaluate(change: Any, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    name = str(getattr(change, "name", "") or "")
    pdb = find_named_item(items, "PodDisruptionBudget", name)
    if pdb is None or not in_audit_scope(pdb, check_replicas=False):
        return [check_result(c, False, f"PodDisruptionBudget/{name} is missing or out of scope", UNKNOWN) for c in CHECK_NAMES]
    values = getattr(change, "values", {}) or {}
    selector = (pdb.get("spec") or {}).get("selector") or {}
    workloads = [
        item for item in items
        if item.get("kind") in ("Deployment", "StatefulSet")
        and _selector_hits(selector, (((item.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels") or {})
    ]
    if not workloads:
        return [
            check_result(CHECK_EXISTS, True, f"PodDisruptionBudget/{name} is present"),
            check_result(CHECK_ALLOWS, False, "no matching workload found for selector", UNKNOWN),
            check_result(CHECK_WORKLOAD, False, "no matching workload found for selector", UNKNOWN),
        ]
    total_replicas = sum(int((w.get("spec") or {}).get("replicas", 1) or 0) for w in workloads)
    checks_allow: list[bool] = []
    details: list[str] = []
    if "spec.maxUnavailable" in values:
        mv = values["spec.maxUnavailable"]
        checks_allow.append((is_strict_int(mv) and mv >= 1) or (parse_percent(mv) or 0) >= 1)
        details.append(f"maxUnavailable={mv!r}")
    if "spec.minAvailable" in values:
        mv = values["spec.minAvailable"]
        if is_strict_int(mv):
            checks_allow.append(total_replicas > mv)
            details.append(f"minAvailable={mv} with replicas={total_replicas}")
        else:
            pct = parse_percent(mv)
            if pct is not None and total_replicas >= 1:
                needed = math.ceil(total_replicas * pct / MAX_PERCENT)
                checks_allow.append((total_replicas - needed) >= 1)
            else:
                checks_allow.append(False)
            details.append(f"minAvailable={mv!r} with replicas={total_replicas}")
    allows = bool(checks_allow) and all(checks_allow)
    detail = "; ".join(details) if details else "no eviction allowance declared"
    settled_results = [rollout_settled(w) for w in workloads]
    healthy = all(ok for ok, _ in settled_results)
    return [
        check_result(CHECK_EXISTS, True, f"PodDisruptionBudget/{name} is present"),
        check_result(CHECK_ALLOWS, allows, detail),
        check_result(CHECK_WORKLOAD, healthy, "; ".join(msg for _, msg in settled_results)),
    ]


_LIVE_CHECKS = make_live_checks(CHECK_NAMES, _evaluate)
unanswered = _LIVE_CHECKS[0]
checks = _LIVE_CHECKS[1]
