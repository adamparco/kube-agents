"""Universal verification gate combining render, invariants, risk, and preflight output."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from risk_classifier.types import ClassificationResult

from . import invariants as inv_engine
from . import render as renderer
from .contract import (
    DISRUPTION_DRAIN,
    DISRUPTION_FORCES_NEW,
    DISRUPTION_IN_PLACE,
    DISRUPTION_NODE_RECREATE,
    DISRUPTION_UNKNOWN,
    MODE_PRE_PR,
    MODE_PREFLIGHT,
    RISK_CRITICAL,
    RISK_HIGH,
    RISK_LOW,
    RISK_MEDIUM,
    RISK_UNKNOWN,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_UNKNOWN,
    AssertionResult,
    RiskSummary,
    VerifyResult,
    combine_disruption,
    compute_verdict,
    load_contract,
    normalize_contract,
)

RISK_ORDER = {
    RISK_LOW: 0,
    RISK_MEDIUM: 1,
    RISK_UNKNOWN: 2,
    RISK_HIGH: 3,
    RISK_CRITICAL: 4,
}
DISRUPTION_TO_RISK = {
    DISRUPTION_IN_PLACE: RISK_LOW,
    DISRUPTION_DRAIN: RISK_MEDIUM,
    DISRUPTION_NODE_RECREATE: RISK_HIGH,
    DISRUPTION_FORCES_NEW: RISK_CRITICAL,
    DISRUPTION_UNKNOWN: RISK_UNKNOWN,
}
DEFAULT_PREFLIGHT_INVARIANTS: tuple[dict[str, Any], ...] = (
    {"type": inv_engine.CHECK_NO_CRED_VALUES_NAME},
    {"type": "no_privileged"},
    {"type": "system_namespaces_excluded"},
    {"type": "pdb_allows_disruption"},
)
KCC_POOL_PREFIX = renderer.KCC_NODE_POOL_KIND + "/"
KCC_POOL_SHAPE = "node_config.machine_type"
KCC_POOL_CREATE = "*"
KCC_POOL_LOCATIONS = "nodeLocations"
KCC_POOL_SEED = "initialNodeCount"
KCC_AUTOSCALING = "autoscaling"
KCC_POOL_MAX = "totalMaxNodeCount"
KCC_ZONE_MAX = "maxNodeCount"
KCC_POOL_SEED_CHECK = "node_pool_seed"
KCC_POOL_OVERLAP = (
    "For a parallel pool, check initialNodeCount per zone against pool-wide totalMaxNodeCount. "
    "Budget overlap as old nodes x old shape plus new nodes x new shape for both vCPU and memory, "
    "including the full creation seed and any additional concurrent surge. Verify quota and IP space."
)
KCC_POOL_MIN_SEED = (
    "{pool}: if the replacement copies these settings, even one node per zone means {zones} new nodes, "
    "above totalMaxNodeCount={maximum}. Resolve the bounds before recommending a manifest."
)
KCC_POOL_SEED_GAP = "{pool}: confirm initialNodeCount, effective node locations and the autoscaling limit before rollout."
KCC_ZONE_SEED_CONFLICT = (
    "{pool}: initialNodeCount={initial} per zone exceeds maxNodeCount={maximum} per zone. "
    "Verify a compatible seed and cap."
)
KCC_POOL_SEED_CONFLICT = (
    "{pool}: initialNodeCount={initial} per zone requests {seed} new nodes across {zones} zones, "
    "above totalMaxNodeCount={maximum}. Verify a compatible seed and cap; do not assume automatic clipping."
)
KCC_NETWORK_FIELDS = frozenset({"network", "subnetwork"})
KCC_NETWORK_REASON = (
    "A different VPC or subnet (ContainerCluster networkRef/subnetworkRef) requires a new cluster. "
    "KCC can reject an immutable edit. If set, deletion-policy: abandon governs CR deletion only. "
    "A Git revert restores intent; verify reconciliation, live networking and pod restarts."
)
KCC_NETWORK_IMPACT = "Replacement risk; KCC can reject the immutable network edit rather than recreate the cluster"
REQUEST_BOUNDS_CHECK = "resource_request_within_limit"
BELOW_FLOOR = "CONTAINER_RESOURCE_BELOW_FLOOR"
PRESSURE_CHECK = "new_workload_resource_pressure"
SCALED_TO_ZERO = "WORKLOAD_SCALED_TO_ZERO"
DEPLOYMENT_IMAGE_CODES = frozenset({
    "PINNED_IMAGE_UPDATE", "UNPINNED_IMAGE_TAG", "IMAGE_DIGEST_PIN_REMOVED", "IMAGE_REPOSITORY_CHANGED",
})
IMAGE_ROLLOUT = "If reconciled, an existing Deployment's image change can trigger a Pod rollout."
ZERO_REPLICAS = "Scaling to zero replicas removes existing Pods without replacing them."
NEW_ZERO_REPLICAS = "A new workload with zero replicas starts no Pods."
INDEPENDENT_DRAIN = "An independent infrastructure change can drain nodes."
OTHER_DISRUPTION = "Other changes may independently disrupt workloads."
QUANTITY_CHECK = "resource_quantity_verifiable"
QUANTITY_GAP = "Resource sizing could not be fully assessed. Check the target schema and server-side dry run."
IMPACT_SEPARATOR = " "
PRESSURE_IMPACT = "Low resource settings could cause pressure after deployment. Check actual demand and available capacity."
NATIVE_WORKLOAD_GROUPS = frozenset({"", "apps", "batch"})
NATIVE_WORKLOAD_VERSION = "v1"
BOUNDS_REJECTION = "Kubernetes rejects the invalid workload before rollout. The rejected change creates no Pods and does not restart existing ones."
BOUNDS_FIX = "Correct the bounds and have the owner verify admission with a server-side dry run (`--dry-run=server`)."
BOUNDS_DETAIL = "{kind}/{name}: {reason}. " + BOUNDS_REJECTION + " " + BOUNDS_FIX
BOUNDS_MIXED_IMPACT = BOUNDS_REJECTION + " Separate changes: {impact}"
BOUNDS_UNVERIFIED_IMPACT = BOUNDS_REJECTION + " Other runtime effects are unverified."
PREFLIGHT_FAILED_RISK = "This change is blocked by the risk assessment. Review the blockers before merging."
PREFLIGHT_HOLD = "do not merge until the blockers below are resolved"
PREFLIGHT_COUNTS = "All checks and technical details ({passed} passed, {failed} failed, {unknown} unknown, 0 N/A)"
MAX_REASONS_IN_SUMMARY = 20
MAX_PREFLIGHT_MARKDOWN_CHARS = 60_000
_TRUNCATION_NOTICE = (
    "\n\n... (output truncated at 60,000 characters; run "
    "`python3 -m agentic.verify preflight --format json` for full details)\n"
)
STATUS_LABELS = {
    VERDICT_PASS: "PASS",
    VERDICT_FAIL: "FAIL",
    VERDICT_UNKNOWN: "UNKNOWN",
}
PROD_PATH_MARKERS = ("/prod/", "/production/", "prod/", "production/")


def _is_prod_path(path: str) -> bool:
    """Return True when a repo-relative path contains an exact `prod` or `production` directory segment."""
    parts = [p for p in str(path).replace("\\", "/").lower().split("/") if p]
    return any(seg in ("prod", "production") for seg in parts[:-1])


def _max_risk(first: str, second: str) -> str:
    return second if RISK_ORDER.get(second, RISK_ORDER[RISK_UNKNOWN]) > RISK_ORDER.get(first, RISK_ORDER[RISK_UNKNOWN]) else first


def _resource_checks(classified: ClassificationResult) -> tuple[list[AssertionResult], str, list[str]]:
    """Separate specific workload effects from the remaining disruption grade.

    The classifier's conservative grade also covers a failed deployment. It
    isn't a prediction that a rejected object will evict Pods. Inspect typed
    reasons before truncation, not raw error text or a PR-wide string match.
    """
    from risk_classifier.k8s_rules import (
        DEPLOYMENT_KIND, IMAGE_CHANGED_AT_ZERO, INVALID_RESOURCE_QUANTITY,
        RESOURCE_REQUEST_EXCEEDS_LIMIT, WORKLOAD_KINDS, ZERO_IMAGE_DETAIL,
    )
    from risk_classifier.types import (
        ACTION_ADD, ACTION_MODIFY, DIM_INPUT_INTEGRITY, DISRUPT_DESTRUCTIVE, DISRUPT_NONE, combine_disruptiveness,
    )

    checks: list[AssertionResult] = []
    rejected = set()
    unverified = set()
    low = set()
    zero = set()
    idle_images = set()
    images = set()
    for reason in classified.reasons:
        ref = reason.resource
        if ref is None:
            continue
        key = (reason.file, ref)
        native = (
            ref.group in NATIVE_WORKLOAD_GROUPS and ref.version == NATIVE_WORKLOAD_VERSION
            and (ref.group, ref.kind) in WORKLOAD_KINDS
        )
        if reason.code in (RESOURCE_REQUEST_EXCEEDS_LIMIT, INVALID_RESOURCE_QUANTITY):
            if not native or reason.dimension == DIM_INPUT_INTEGRITY:
                unverified.add(key)
                continue
            rejected.add(key)
            if len(checks) < MAX_REASONS_IN_SUMMARY:
                checks.append(AssertionResult(
                    REQUEST_BOUNDS_CHECK, VERDICT_FAIL,
                    BOUNDS_DETAIL.format(kind=ref.kind, name=ref.name, reason=reason.message),
                    evidence=reason.file,
                ))
        elif native:
            if reason.code == SCALED_TO_ZERO:
                zero.add(key)
            elif reason.code == IMAGE_CHANGED_AT_ZERO:
                idle_images.add(key)
            elif reason.code in DEPLOYMENT_IMAGE_CODES and ref.kind == DEPLOYMENT_KIND:
                images.add(key)
            elif reason.code == BELOW_FLOOR:
                low.add(key)
    if unverified:
        checks.append(AssertionResult(QUANTITY_CHECK, VERDICT_UNKNOWN, QUANTITY_GAP))
    # A sizing floor is not API validation. A new workload has no existing
    # Pods to roll, unlike a template update to an existing Deployment.
    pressure = {
        (item.file, item.ref) for item in classified.resources
        if item.action == ACTION_ADD and (item.file, item.ref) in low
    } - rejected - unverified
    if pressure:
        checks.append(AssertionResult(PRESSURE_CHECK, VERDICT_UNKNOWN, PRESSURE_IMPACT))
    if not (checks or zero or images or idle_images):
        return [], classified.disruptiveness, []

    # File grades already include their resources. Recombine at object scope
    # instead of counting the same immutable, rejected Job as a replacement.
    # Keep unrelated resources in that file, plus file-only inputs such as TF.
    remaining = DISRUPT_NONE
    effects: list[str] = []
    scoped_files = set()
    for item in classified.resources:
        key = (item.file, item.ref)
        if key in rejected:
            scoped_files.add(item.file)
            continue
        if item.disruptiveness == DISRUPT_DESTRUCTIVE:
            remaining = DISRUPT_DESTRUCTIVE
            continue
        if key in zero:
            effects.append(NEW_ZERO_REPLICAS if item.action == ACTION_ADD else ZERO_REPLICAS)
        elif key in idle_images:
            effects.append(ZERO_IMAGE_DETAIL)
        elif key in images and item.action == ACTION_MODIFY:
            # Uncertain sizing is a hold, not a rejection. The independent
            # template change can still roll Pods if admitted.
            effects.append(IMAGE_ROLLOUT)
        elif key not in pressure and key not in unverified:
            remaining = combine_disruptiveness(remaining, item.disruptiveness)
            continue
        scoped_files.add(item.file)
    for item in classified.files:
        if item.path not in scoped_files:
            remaining = combine_disruptiveness(remaining, item.disruptiveness)
    return checks, remaining, list(dict.fromkeys(effects))


def _pool_sizing(rendered: Mapping[str, Any]) -> tuple[list[str], list[AssertionResult]]:
    """Check declared KCC creates. A hypothetical replacement only merits advice."""
    targets = dict.fromkeys(
        (change["resource"], change["field"])
        for change in rendered.get("attribute_changes") or ()
        if isinstance(change, Mapping) and change.get("source") == renderer.FORMAT_KCC
        and isinstance(change.get("resource"), str) and change["resource"].startswith(KCC_POOL_PREFIX)
        and (change.get("field") == KCC_POOL_SHAPE or (
            change.get("field") == KCC_POOL_CREATE and change.get("before") is None and change.get("after")
        ))
    )
    if not targets:
        return [], []
    notes = [KCC_POOL_OVERLAP] if any(field == KCC_POOL_SHAPE for _, field in targets) else []
    checks = []
    # Attribute changes identify a pool by kind/name, not namespace. Never
    # borrow zoning or bounds from a same-named object in another overlay.
    specs = {}
    for obj in rendered.get("objects_after") or ():
        if not isinstance(obj, Mapping) or obj.get("kind") != renderer.KCC_NODE_POOL_KIND:
            continue
        if not str(obj.get("apiVersion")).startswith(renderer.KCC_GKE_API_PREFIX):
            continue
        meta = obj.get("metadata")
        if isinstance(meta, Mapping):
            pool = KCC_POOL_PREFIX + str(meta.get("name"))
            specs[pool] = None if pool in specs else obj.get("spec")
    for pool, changed in targets:
        spec = specs.get(pool)
        if not isinstance(spec, Mapping):
            if changed == KCC_POOL_CREATE and pool in specs:
                checks.append(AssertionResult(KCC_POOL_SEED_CHECK, VERDICT_UNKNOWN, KCC_POOL_SEED_GAP.format(pool=pool)))
            continue
        bounds = spec.get(KCC_AUTOSCALING)
        if not isinstance(bounds, Mapping) or (KCC_POOL_MAX not in bounds and KCC_ZONE_MAX not in bounds):
            continue
        pool_wide = KCC_POOL_MAX in bounds
        maximum = bounds[KCC_POOL_MAX if pool_wide else KCC_ZONE_MAX]
        locations = spec.get(KCC_POOL_LOCATIONS)
        zones = len(locations) if (
            isinstance(locations, list) and all(isinstance(z, str) and z.strip() for z in locations)
            and len(set(locations)) == len(locations)
        ) else 0
        known = type(maximum) is int and maximum >= 0 and not (pool_wide and KCC_ZONE_MAX in bounds)
        if changed == KCC_POOL_SHAPE:
            if pool_wide and known and zones > maximum:
                notes.append(KCC_POOL_MIN_SEED.format(pool=pool, zones=zones, maximum=maximum))
            continue
        if KCC_POOL_SEED not in spec:
            continue
        initial = spec[KCC_POOL_SEED]
        if not known or type(initial) is not int or initial < 0 or (pool_wide and not zones):
            detail = KCC_POOL_SEED_GAP.format(pool=pool)
        elif not pool_wide and initial > maximum:
            detail = KCC_ZONE_SEED_CONFLICT.format(pool=pool, initial=initial, maximum=maximum)
        elif pool_wide and initial * zones > maximum:
            detail = KCC_POOL_SEED_CONFLICT.format(pool=pool, initial=initial, zones=zones,
                                                   seed=initial * zones, maximum=maximum)
        else:
            continue
        # Hold for verification, not a prediction of API acceptance or rejection.
        checks.append(AssertionResult(KCC_POOL_SEED_CHECK, VERDICT_UNKNOWN, detail))
    return notes, checks


def _assess_risk(
    rendered: Mapping[str, Any], *, repo_dir: str | Path | None = None
) -> tuple[RiskSummary, list[AssertionResult]]:
    """Grade risk and disruption using `risk_classifier` plus rendered TF/KCC facts."""
    from risk_classifier.classifier import classify_changes
    from risk_classifier.types import CHANGE_ADDED, CHANGE_DELETED, CHANGE_MODIFIED, FileChange

    disruption = str(rendered.get("disruption") or DISRUPTION_IN_PLACE)
    reasons, pool_checks = _pool_sizing(rendered)
    # A PR may mix Terraform replacements, KCC deletes (field "*") and edits.
    # The aggregate format and disruption alone do not identify an update.
    if any(
        isinstance(change, Mapping)
        and change.get("source") == renderer.FORMAT_KCC
        and change.get("disruption") == DISRUPTION_FORCES_NEW
        and str(change.get("resource")).partition("/")[0] == renderer.KCC_CLUSTER_KIND
        and str(change.get("field")).partition(".")[0] in KCC_NETWORK_FIELDS
        for change in rendered.get("attribute_changes") or ()
    ):
        reasons.append(KCC_NETWORK_REASON)
    errors = [str(e) for e in (rendered.get("errors") or [])]
    reasons.extend(errors)
    oversized_files = {str(p) for p in (rendered.get("oversized_files") or ())}

    file_changes: list[FileChange] = []
    seen_paths: set[str] = set()
    covered_paths: set[str] = set()
    rendered_pkg_roots: list[tuple[str, str]] = []
    for entry in rendered.get("rendered_files") or []:
        if not isinstance(entry, Mapping):
            continue
        path = str(entry.get("path") or "rendered.yaml")
        fmt = str(entry.get("format") or "")
        before_text = str(entry.get("before") or "")
        after_text = str(entry.get("after") or "")
        if before_text and after_text:
            ctype = CHANGE_MODIFIED
        elif after_text:
            ctype = CHANGE_ADDED
        else:
            ctype = CHANGE_DELETED
        is_rendered = fmt in (renderer.FORMAT_HELM, renderer.FORMAT_KUSTOMIZE)
        if is_rendered:
            if isinstance(entry.get("covered_files"), Sequence) and not isinstance(entry.get("covered_files"), (str, bytes)):
                covered_paths.update(str(p) for p in entry["covered_files"])
            else:
                rendered_pkg_roots.append((fmt, str(entry.get("root") or "")))
        file_changes.append(
            FileChange(
                path=path,
                change_type=ctype,
                before=before_text.encode("utf-8") if before_text else None,
                after=after_text.encode("utf-8") if after_text else None,
                rendered=is_rendered,
            )
        )
        seen_paths.add(path)

    def _is_covered_source(rel_path: str) -> bool:
        if rel_path in covered_paths:
            return True
        return any(renderer._is_rendered_package_input(rel_path, fmt, root) for fmt, root in rendered_pkg_roots)

    for rel, pair in sorted((rendered.get("raw_files") or {}).items()):
        rel_str = str(rel)
        if not isinstance(pair, Mapping) or rel_str in seen_paths or _is_covered_source(rel_str):
            continue
        before_text = pair.get("before")
        after_text = pair.get("after")
        is_oversized = rel_str in oversized_files or (before_text is None and after_text is None)
        if before_text is not None and after_text is not None:
            ctype = CHANGE_MODIFIED
        elif after_text is not None:
            ctype = CHANGE_ADDED
        elif before_text is not None:
            ctype = CHANGE_DELETED
        else:
            ctype = CHANGE_MODIFIED
        file_changes.append(
            FileChange(
                path=rel_str,
                change_type=ctype,
                before=before_text.encode("utf-8") if isinstance(before_text, str) else None,
                after=after_text.encode("utf-8") if isinstance(after_text, str) else None,
                oversized=is_oversized,
            )
        )
        seen_paths.add(rel_str)

    # Forward any remaining changed files (including non-YAML/non-TF, binary, or skipped files)
    # so governance files like CODEOWNERS and scripts can never be silently ignored.
    changed_files = [str(p) for p in (rendered.get("changed_files") or ())]
    for rel_str in changed_files:
        if rel_str in seen_paths or _is_covered_source(rel_str):
            continue
        file_changes.append(
            FileChange(
                path=rel_str,
                change_type=CHANGE_MODIFIED,
                before=None,
                after=None,
                oversized=(rel_str in oversized_files or bool(rendered.get("diff_truncated"))),
            )
        )
        seen_paths.add(rel_str)

    level = RISK_LOW
    resource_checks: list[AssertionResult] = []
    runtime_detail = ""
    supported = not errors and not bool(rendered.get("has_unknown"))
    if file_changes:
        classified = classify_changes(file_changes)
        resource_checks, remaining, effects = _resource_checks(classified)
        level = classified.risk_level
        supported = supported and classified.supported
        for reason in classified.reasons[:MAX_REASONS_IN_SUMMARY]:
            reasons.append(f"{reason.code}: {reason.message}")
        if remaining == "destructive":
            disruption = combine_disruption(disruption, DISRUPTION_FORCES_NEW)
        elif remaining == "disruptive":
            disruption = combine_disruption(disruption, DISRUPTION_DRAIN)
        elif remaining == "unknown" and not (rendered.get("attribute_changes") or []):
            disruption = combine_disruption(disruption, DISRUPTION_UNKNOWN)
        if effects and disruption == DISRUPTION_DRAIN:
            effects.append(INDEPENDENT_DRAIN if rendered.get("disruption") == DISRUPTION_DRAIN else OTHER_DISRUPTION)
        if IMAGE_ROLLOUT in effects:
            disruption = combine_disruption(disruption, DISRUPTION_DRAIN)
        elif (resource_checks or effects) and disruption == DISRUPTION_IN_PLACE:
            # v1 has no rollout type for rejection or zero replicas.
            disruption = DISRUPTION_UNKNOWN
            if not resource_checks:
                supported = False
        if effects:
            runtime_detail = IMPACT_SEPARATOR.join(effects)
            reasons.insert(0, runtime_detail)
    elif rendered.get("attribute_changes"):
        for ch in rendered.get("attribute_changes") or []:
            if isinstance(ch, Mapping):
                reasons.append(f"{ch.get('resource')}.{ch.get('field')}: {ch.get('disruption')}")
        level = DISRUPTION_TO_RISK.get(disruption, RISK_UNKNOWN)
    elif rendered.get("has_unknown") or errors or changed_files:
        level = RISK_UNKNOWN
        supported = False

    if repo_dir is not None and any(_is_prod_path(p) for p in changed_files):
        if level == RISK_LOW and changed_files:
            level = RISK_MEDIUM

    attr_risk = DISRUPTION_TO_RISK.get(disruption, RISK_UNKNOWN)
    if rendered.get("attribute_changes"):
        level = _max_risk(level, attr_risk)
    if rendered.get("has_unknown") or errors or not supported:
        level = _max_risk(level, RISK_UNKNOWN)
        supported = False

    deduped_reasons = tuple(dict.fromkeys(reasons))[:MAX_REASONS_IN_SUMMARY]
    return RiskSummary(
        level=level, supported=supported, disruption=disruption, reasons=deduped_reasons, runtime_detail=runtime_detail,
    ), [*resource_checks, *pool_checks]


def _compute_blockers(
    assertions: Sequence[AssertionResult],
    risk: RiskSummary,
    rendered: Mapping[str, Any],
    context: Mapping[str, Any],
    contract: Mapping[str, Any],
) -> tuple[list[str], bool]:
    blockers: list[str] = []
    for err in rendered.get("errors") or []:
        blockers.append(f"render: {err}")
    for item in assertions:
        if item.status == VERDICT_FAIL:
            blockers.append(f"assertion failed ({item.name}): {item.detail}")
        elif item.status == VERDICT_UNKNOWN:
            blockers.append(f"assertion unknown ({item.name}): {item.detail}")
    if risk.level == RISK_CRITICAL:
        blockers.append("risk level is critical")
    if not risk.supported:
        blockers.append(f"risk is unsupported (level={risk.level})")
    if risk.disruption in (DISRUPTION_NODE_RECREATE, DISRUPTION_FORCES_NEW, DISRUPTION_UNKNOWN):
        blockers.append(f"disruption classification is {risk.disruption}")
    if context.get("autonomy_paused") is True:
        blockers.append("autonomy is paused")
    max_risk = str(contract.get("max_risk") or RISK_LOW)
    eligible = (
        not blockers
        and bool(contract.get("automerge_opt_in"))
        and RISK_ORDER.get(risk.level, RISK_ORDER[RISK_UNKNOWN]) <= RISK_ORDER[max_risk]
        and risk.disruption == DISRUPTION_IN_PLACE
    )
    return blockers, eligible


def _load_json_optional(value: Mapping[str, Any] | str | Path | None) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return dict(value)
    data = json.loads(Path(value).read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError(f"expected JSON object in {value}")
    return dict(data)


def run_check(
    contract: Mapping[str, Any] | str | Path,
    *,
    repo_dir: str | Path | None = None,
    base_ref: str | None = None,
    head_ref: str | None = None,
    diff_text: str | None = None,
    rendered_data: Mapping[str, Any] | None = None,
    receipts: Sequence[Mapping[str, Any]] = (),
    context: Mapping[str, Any] | None = None,
    mode: str | None = None,
    plan_json: Mapping[str, Any] | str | Path | None = None,
    provider_schema: Mapping[str, Any] | str | Path | None = None,
    no_hooks: bool = False,
    max_changed_files: int = renderer.DEFAULT_MAX_CHANGED_FILES,
) -> VerifyResult:
    """Run rendering, invariant evaluation, and risk grading for a contract."""
    norm_contract = normalize_contract(contract) if isinstance(contract, Mapping) else load_contract(contract)
    ctx = dict(context or {})
    if rendered_data is not None:
        rendered = dict(rendered_data)
    else:
        rendered = renderer.render_changes(
            repo_dir=repo_dir,
            base_ref=base_ref,
            head_ref=head_ref,
            diff_text=diff_text,
            plan_json=_load_json_optional(plan_json),
            provider_schema=_load_json_optional(provider_schema),
            no_hooks=no_hooks,
            max_changed_files=max_changed_files,
        )
    inv_list = list(norm_contract["invariants"])
    if norm_contract.get("require_receipts") and not any(
        (isinstance(i, str) and i == "command_receipts_present")
        or (isinstance(i, Mapping) and (i.get("type") or i.get("kind")) == "command_receipts_present")
        for i in inv_list
    ):
        inv_list.insert(0, {"type": "command_receipts_present"})

    assertions = inv_engine.evaluate_all(inv_list, rendered, receipts=receipts, context=ctx)
    rendered_unknown = bool(rendered.get("has_unknown") or rendered.get("errors"))
    risk, resource_checks = _assess_risk(rendered, repo_dir=repo_dir)
    assertions.extend(resource_checks)
    verdict = compute_verdict(
        assertions,
        allow_empty=bool(norm_contract.get("allow_empty")),
        rendered_unknown=rendered_unknown,
    )
    if risk.level == RISK_CRITICAL or risk.disruption == DISRUPTION_FORCES_NEW:
        verdict = VERDICT_FAIL
    elif (not risk.supported or risk.level == RISK_UNKNOWN) and verdict == VERDICT_PASS:
        verdict = VERDICT_UNKNOWN
    blockers, automerge_eligible = _compute_blockers(assertions, risk, rendered, ctx, norm_contract)
    if verdict != VERDICT_PASS:
        automerge_eligible = False

    return VerifyResult(
        mode=mode or norm_contract["mode"] or MODE_PRE_PR,
        verdict=verdict,
        risk=risk,
        rendered_formats=tuple(str(f) for f in (rendered.get("rendered_formats") or [])),
        assertions=tuple(assertions),
        automerge_eligible=automerge_eligible,
        blockers=tuple(blockers),
    )


def default_preflight_contract() -> dict[str, Any]:
    """Return the built-in default PR preflight contract."""
    return {
        "name": "default-preflight",
        "mode": MODE_PREFLIGHT,
        "allow_empty": True,
        "require_receipts": False,
        "invariants": list(DEFAULT_PREFLIGHT_INVARIANTS),
    }


def _load_formatting_helpers() -> tuple[Any, Any, Any, Any]:
    """Lazy-import `agentic.formatting` helpers with clean stdlib fallbacks."""
    try:
        from agentic.formatting import (
            format_disruption,
            format_invariant_label,
            format_risk_reason,
            render_details,
        )

        return render_details, format_disruption, format_risk_reason, format_invariant_label
    except Exception:  # noqa: BLE001 -- keep verify standalone if formatting is absent
        def _render_details(summary: str, body: str) -> str:
            safe = " ".join(str(summary).split()).replace("<", "&lt;").replace(">", "&gt;")
            cleaned = str(body).strip()
            if not cleaned:
                return f"<details>\n<summary>{safe}</summary>\n\n</details>"
            return f"<details>\n<summary>{safe}</summary>\n\n{cleaned}\n\n</details>"

        def _format_disruption(disruption: str) -> str:
            labels = {
                DISRUPTION_IN_PLACE: "No pod restarts expected (in-place)",
                DISRUPTION_DRAIN: "Pods moved or restarted on other nodes (drain)",
                DISRUPTION_NODE_RECREATE: "Node VMs recreated; local temporary storage wiped (node-recreate)",
                DISRUPTION_FORCES_NEW: "Resource destroyed and recreated (forces-new)",
                DISRUPTION_UNKNOWN: "Runtime impact could not be confirmed (unknown)",
            }
            key = str(disruption or DISRUPTION_UNKNOWN).strip().lower()
            return labels.get(key, f"{key.replace('-', ' ').capitalize()} ({key})")

        def _format_risk_reason(reason: str) -> str:
            text = str(reason or "").strip()
            if ":" in text:
                code, detail = text.split(":", 1)
                if code.strip().isupper() and "_" in code:
                    return f"{code.strip().lower().replace('_', ' ')}: {detail.strip()}"
            return text

        def _format_invariant_label(name: str) -> str:
            key = str(name or "").strip()
            return key.replace("_", " ").capitalize() if key else ""

        return _render_details, _format_disruption, _format_risk_reason, _format_invariant_label


def format_preflight_markdown(result: VerifyResult) -> str:
    """Render a `kube-agents.verify/v1` result as Markdown for PR comments."""
    render_details, format_disruption, format_risk_reason, format_invariant_label = _load_formatting_helpers()
    status = STATUS_LABELS[result.verdict]
    formats = ", ".join(result.rendered_formats) if result.rendered_formats else "none"

    failing = [item for item in result.assertions if item.status == VERDICT_FAIL]
    unknown = [item for item in result.assertions if item.status == VERDICT_UNKNOWN]
    passing = [item for item in result.assertions if item.status == VERDICT_PASS]
    attention = [*failing, *unknown]

    if result.verdict == VERDICT_PASS:
        if result.blockers:
            lead = "All checks passed, though review the flagged blocker(s) below before merging."
            decision_note = "checks passed; review flagged items before merging"
        else:
            lead = "No blocking issues were found; this change is ready for human review."
            decision_note = "ready for human review"
    elif result.verdict == VERDICT_FAIL and not failing:
        # A risk veto isn't a failing assertion. Blockers may also name the
        # same finding twice, or describe unknowns rather than failures.
        lead, decision_note = PREFLIGHT_FAILED_RISK, PREFLIGHT_HOLD
    elif result.verdict == VERDICT_FAIL:
        issue_count = len(failing)
        lead = (
            f"This change failed {issue_count} check(s) and should not be merged "
            "until the blocker(s) below are fixed."
        )
        decision_note = f"do not merge until {issue_count} issue(s) below are fixed"
    else:
        lead = "Verification could not be completed, so this change is held pending more details."
        decision_note = "held pending verification (fail-closed)"

    disruption_text = format_disruption(result.risk.disruption)
    if result.risk.disruption == DISRUPTION_FORCES_NEW and KCC_NETWORK_REASON in result.risk.reasons:
        disruption_text = KCC_NETWORK_IMPACT
    if result.risk.runtime_detail:
        if result.risk.disruption in (DISRUPTION_FORCES_NEW, DISRUPTION_NODE_RECREATE):
            disruption_text = IMPACT_SEPARATOR.join((result.risk.runtime_detail, disruption_text))
        else:
            disruption_text = result.risk.runtime_detail
    if any(item.name == REQUEST_BOUNDS_CHECK for item in failing):
        if result.risk.disruption == DISRUPTION_UNKNOWN and not result.risk.runtime_detail:
            disruption_text = BOUNDS_UNVERIFIED_IMPACT
        else:
            disruption_text = BOUNDS_MIXED_IMPACT.format(impact=disruption_text)
    elif not result.risk.runtime_detail and result.risk.disruption == DISRUPTION_UNKNOWN:
        if any(item.name == QUANTITY_CHECK for item in unknown):
            disruption_text = QUANTITY_GAP
        elif any(item.name == PRESSURE_CHECK for item in unknown):
            disruption_text = PRESSURE_IMPACT
    if result.risk.disruption and result.risk.disruption not in disruption_text:
        disruption_text = f"{disruption_text} (`{result.risk.disruption}`)"
    if result.verdict == VERDICT_FAIL and result.risk.disruption == DISRUPTION_IN_PLACE:
        disruption_text = f"{disruption_text} - blocked for policy/check reasons, not pod restarts"

    risk_note = "" if result.risk.supported else " (unverified / unsupported)"
    lines = [
        f"## Verification Preflight: {status}",
        "",
        lead,
        "",
        f"- **Merge decision (Verdict):** `{status}` - {decision_note}",
        f"- **Runtime disruption:** {disruption_text}",
        f"- **Risk level:** `{result.risk.level}`{risk_note}",
        f"- **Rendered formats:** {formats}",
    ]

    if result.blockers:
        lines.extend(["", "### Blockers", ""])
        for blocker in result.blockers:
            lines.append(f"- {format_risk_reason(blocker) or blocker}")

    if attention:
        lines.extend([
            "",
            "### Checks Needing Attention",
            "",
            "| Check | Status | Detail |",
            "| --- | --- | --- |",
        ])
        for item in attention:
            label = format_invariant_label(item.name) or item.name
            safe_detail = item.detail.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {label} (`{item.name}`) | `{STATUS_LABELS[item.status]}` | {safe_detail} |")

    detail_parts: list[str] = []
    if passing:
        pass_lines = [
            "| Check | Status | Detail |",
            "| --- | --- | --- |",
        ]
        for item in passing:
            label = format_invariant_label(item.name) or item.name
            safe_detail = item.detail.replace("|", "\\|").replace("\n", " ")
            pass_lines.append(f"| {label} (`{item.name}`) | `PASS` | {safe_detail} |")
        detail_parts.append("\n".join(pass_lines))

    meta_lines = [
        f"- **automerge_eligible:** `{str(result.automerge_eligible).lower()}`",
        f"- **Risk classifier supported:** `{str(result.risk.supported).lower()}`",
    ]
    if result.risk.reasons:
        meta_lines.append("- **Risk reasons (translated):**")
        for reason in result.risk.reasons:
            meta_lines.append(f"  - {format_risk_reason(reason) or reason}")
        meta_lines.append("- **Raw risk codes (`risk.reasons`):**")
        for reason in result.risk.reasons:
            meta_lines.append(f"  - `{reason}`")
    detail_parts.append("\n".join(meta_lines))

    summary_label = PREFLIGHT_COUNTS.format(passed=len(passing), failed=len(failing), unknown=len(unknown))
    lines.extend(["", render_details(summary_label, "\n\n".join(detail_parts)), ""])

    output = "\n".join(lines)
    if len(output) > MAX_PREFLIGHT_MARKDOWN_CHARS:
        closing = "\n\n</details>"
        budget = MAX_PREFLIGHT_MARKDOWN_CHARS - len(_TRUNCATION_NOTICE) - len(closing)
        head = output[: max(0, budget)].rstrip()
        if head.count("<details>") > head.count("</details>"):
            head = head + closing
        output = head + _TRUNCATION_NOTICE
        if len(output) > MAX_PREFLIGHT_MARKDOWN_CHARS:
            output = output[:MAX_PREFLIGHT_MARKDOWN_CHARS]
    return output


def run_preflight(
    *,
    repo_dir: str | Path,
    base_ref: str | None = None,
    head_ref: str | None = None,
    diff_text: str | None = None,
    contract: Mapping[str, Any] | str | Path | None = None,
    receipts: Any = None,
    context: Mapping[str, Any] | None = None,
    plan_json: Mapping[str, Any] | str | Path | None = None,
    provider_schema: Mapping[str, Any] | str | Path | None = None,
    no_hooks: bool = False,
    max_changed_files: int = renderer.DEFAULT_MAX_CHANGED_FILES,
) -> tuple[VerifyResult, str]:
    """Run PR preflight and return `(VerifyResult, markdown_summary)`."""
    effective_contract = contract if contract is not None else default_preflight_contract()
    result = run_check(
        effective_contract,
        repo_dir=repo_dir,
        base_ref=base_ref,
        head_ref=head_ref,
        diff_text=diff_text,
        receipts=receipts,
        context=context,
        mode=MODE_PREFLIGHT,
        plan_json=plan_json,
        provider_schema=provider_schema,
        no_hooks=no_hooks,
        max_changed_files=max_changed_files,
    )
    return result, format_preflight_markdown(result)
