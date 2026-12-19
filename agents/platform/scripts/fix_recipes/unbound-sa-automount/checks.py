"""Live namespace safety checks for `unbound-sa-automount`. Stdlib only."""

from __future__ import annotations

from typing import Any

from agentic.verify.declarative_recipe import (
    UNKNOWN,
    check_result,
    find_named_item,
    in_audit_scope,
    make_live_checks,
)

read_kinds = "serviceaccounts,rolebindings"
CHECK_EXISTS = "service-account-exists"
CHECK_MOUNTED = "token-currently-mounted"
CHECK_UNBOUND = "no-local-role-binding"
CHECK_NAMES = (CHECK_EXISTS, CHECK_MOUNTED, CHECK_UNBOUND)


def _evaluate(change: Any, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    name = str(getattr(change, "name", "") or "")
    namespace = str(getattr(change, "namespace", "") or "")
    sa = find_named_item(items, "ServiceAccount", name)
    if sa is None or not in_audit_scope(sa, check_replicas=False):
        return [check_result(c, False, f"ServiceAccount/{name} is missing or out of scope", UNKNOWN) for c in CHECK_NAMES]
    mounted = sa.get("automountServiceAccountToken") is not False
    bound_by = sorted(
        str((rb.get("metadata") or {}).get("name") or "")
        for rb in items
        if rb.get("kind") == "RoleBinding"
        and any(
            isinstance(subj, dict)
            and subj.get("kind") == "ServiceAccount"
            and subj.get("name") == name
            and (not subj.get("namespace") or subj.get("namespace") == namespace)
            for subj in (rb.get("subjects") or [])
        )
    )
    return [
        check_result(CHECK_EXISTS, True, f"ServiceAccount/{name} is present and in scope"),
        check_result(
            CHECK_MOUNTED,
            mounted,
            "automountServiceAccountToken is currently enabled" if mounted else "automountServiceAccountToken is already false",
        ),
        check_result(
            CHECK_UNBOUND,
            not bound_by,
            f"referenced by RoleBinding(s): {', '.join(bound_by)}" if bound_by else "no RoleBinding references this ServiceAccount",
        ),
    ]


_LIVE_CHECKS = make_live_checks(CHECK_NAMES, _evaluate)
unanswered = _LIVE_CHECKS[0]
checks = _LIVE_CHECKS[1]
