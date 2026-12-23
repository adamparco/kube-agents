"""Rolling-window aggregation and formatters for the P5 outcome ledger.

Computes executive and per-capability metrics over a rolling day window while
keeping ``modeled_monthly_usd`` and ``verified_monthly_usd`` strictly separate.
Supports JSON, QBR-ready Markdown, CSV, and ``kube-agents.chat/v1`` card output.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from . import evidence, schema
from .store import OutcomeStore

DEFAULT_SUMMARY_DAYS = 30
DEFAULT_HOST_MONTHLY_USD = 0.0
HOST_MONTHLY_USD_ENV = "VALUE_LEDGER_HOST_MONTHLY_USD"
PERCENTILE_95 = 0.95
PERCENT_MULTIPLIER = 100.0
CSV_TOTAL_LABEL = "TOTAL"
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
MAX_CSV_RECEIPT_DIGESTS = 20

LLM_COST_SOURCE_ATTRIBUTED = "attributed"
LLM_COST_SOURCE_PARTIAL = "partial"
LLM_COST_SOURCE_UNATTRIBUTED = "unattributed"
LLM_COST_SOURCE_NONE = "none"

# kube-agents.chat/v1 validator caps (docs/designs/spec-a2a-payloads.md).
CARD_HEADLINE_MAX = 150
CHAT_NOTE_MAX = 300
CARD_DETAIL_MAX = 2000
CARD_ROWS_MAX = 20
CARD_ROW_TEXT_MAX = 300
CARD_ROW_DETAIL_MAX = 300
CARD_AFTER_MAX = 5
CARD_AFTER_LINE_MAX = 300
CARD_FOLD_TITLE_MAX = 40
CARD_TABLE_ROWS_MAX = 50
CARD_TABLE_CELL_MAX = 200
CARD_TONE_SUCCESS = "success"
CARD_TONE_ATTENTION = "attention"
CARD_MARK_ASK = "cost"
CARD_MARK_SETTLE = "done"
TRUNCATION_ELLIPSIS = "..."
TRUNCATION_ELLIPSIS_LEN = len(TRUNCATION_ELLIPSIS)

VALUE_METHODOLOGY = (
    "Window-aligned ratio: (verified_monthly_usd * (days / 30.0)) / "
    "(llm_cost_usd + host_monthly_usd * (days / 30.0)). "
    "Returns null when total_agent_cost_usd == 0 or verified_monthly_usd == 0. "
    "modeled_monthly_usd is never merged into verified_monthly_usd or ROI. "
    "Only non-review runs with status=verified (excluding reverted, open, and closed PRs) "
    "count toward verified_monthly_usd. "
    "Non-mutating PR-gate reviews (trigger_kind=pr) are excluded from prs_opened and PR merge rates. "
    "pr_merge_rate = prs_merged / prs_opened; pr_unedited_rate = prs_merged_unedited / prs_merged. "
    "Rates are unavailable for incomplete PR coverage. prs_opened counts distinct tracked "
    "PR identities, including same-repository proposals linked alongside the primary PR. "
    "Linked-only states are unknown. Findings are observations, not unique issues. "
    "Only verified non-review outcomes without open or closed PRs count as fixes. "
    "PR review clearances do not establish deployment. Host share uses all runs before filtering."
)

RECEIPT_COLUMNS = ("receipt_runs_sampled", *evidence.receipt_counts([]))
OPENING_STATES = ("open", "merged", "closed", "unknown")
CSV_COLUMNS = (
    "capability",
    "runs_total",
    *(f"runs_{status}" for status in schema.SORTED_STATUSES),
    "findings_total",
    "findings_fixed",
    "incidents_triaged",
    "incidents_avoided",
    "median_time_to_triage_s",
    "p95_time_to_triage_s",
    "prs_opened",
    "prs_merged_unedited",
    "prs_merged_edited",
    "prs_closed",
    "pr_merge_rate",
    "pr_unedited_rate",
    "modeled_monthly_usd",
    "verified_monthly_usd",
    "llm_cost_usd",
    "runs_with_cost",
    "cost_attribution_coverage",
    "llm_cost_source",
    "estimated_host_cost_usd",
    "total_agent_cost_usd",
    "verified_roi_ratio",
    "evidence_sha256",
    "receipt_sha256s",
    "report_sha256",
    "findings_cleared_on_review",
    "prs_state_unknown",
    "pr_runs_unidentified",
    *RECEIPT_COLUMNS,
    "confirmed_github_openings",
    *(f"confirmed_github_{state}" for state in OPENING_STATES),
)


def default_host_monthly_usd(env_var: str = HOST_MONTHLY_USD_ENV) -> float:
    """Return validated monthly host cost from ``env_var``, or ``0.0`` when unset/invalid."""
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return float(DEFAULT_HOST_MONTHLY_USD)
    try:
        val = float(raw)
    except (ValueError, OverflowError):
        return float(DEFAULT_HOST_MONTHLY_USD)
    if not math.isfinite(val) or val < 0.0 or val > schema.MAX_USD:
        return float(DEFAULT_HOST_MONTHLY_USD)
    return val


def _llm_cost_source(runs_total: int, runs_with_cost: int) -> str:
    if runs_total <= 0:
        return LLM_COST_SOURCE_NONE
    if runs_with_cost <= 0:
        return LLM_COST_SOURCE_UNATTRIBUTED
    if runs_with_cost < runs_total:
        return LLM_COST_SOURCE_PARTIAL
    return LLM_COST_SOURCE_ATTRIBUTED


def _aggregate_groups(
    groups: list[dict[str, Any]],
    *,
    days: int,
    estimated_host_cost_usd: float,
    proposals: dict[str, int],
    triage_percentiles: dict[str, float | None] | None = None,
) -> dict[str, Any]:
    runs_by_status = {status: 0 for status in schema.SORTED_STATUSES}
    runs_total = 0
    findings_total = 0
    findings_fixed = 0
    incidents_triaged = 0
    incidents_avoided = 0
    findings_cleared_on_review = 0
    pr_runs = 0
    prs_opened = proposals.get("prs_opened", 0)
    prs_merged_unedited = proposals.get("prs_merged_unedited", 0)
    prs_merged_edited = proposals.get("prs_merged_edited", 0)
    prs_closed = proposals.get("prs_closed", 0)
    prs_state_unknown = proposals.get("prs_state_unknown", 0)
    modeled_monthly_usd = 0.0
    verified_monthly_usd = 0.0
    llm_cost_usd = 0.0
    runs_with_cost = 0

    for grp in groups:
        count = int(grp["runs_count"])
        if count <= 0:
            continue
        runs_total += count
        status = str(grp["status"])
        if status in runs_by_status:
            runs_by_status[status] += count
        findings_total += int(grp["findings_total"])
        incidents_triaged += int(grp["incidents_triaged"])
        incidents_avoided += int(grp["incidents_avoided"])
        pr_state = str(grp["pr_state"])
        is_pr_review = bool(grp["is_pr_review"])
        if is_pr_review:
            findings_cleared_on_review += int(grp["findings_fixed"])
        elif pr_state != schema.PR_STATE_NONE:
            pr_runs += count
        modeled_val = float(grp["modeled_monthly_usd"])
        verified_val = float(grp["verified_monthly_usd"])
        cost_val = float(grp["token_cost_usd"])
        if not (math.isfinite(modeled_val) and math.isfinite(verified_val) and math.isfinite(cost_val)):
            raise schema.ValidationError("ledger contains non-finite USD totals")
        modeled_monthly_usd += modeled_val
        if schema.is_verified(status, pr_state, is_pr_review):
            findings_fixed += int(grp["findings_fixed"])
            verified_monthly_usd += verified_val
        llm_cost_usd += cost_val
        runs_with_cost += int(grp.get("runs_with_cost", 0))

    modeled_monthly_usd = max(0.0, modeled_monthly_usd)
    verified_monthly_usd = max(0.0, verified_monthly_usd)
    llm_cost_usd = max(0.0, llm_cost_usd)
    runs_with_cost = max(0, min(runs_with_cost, runs_total))
    if not (
        math.isfinite(modeled_monthly_usd)
        and math.isfinite(verified_monthly_usd)
        and math.isfinite(llm_cost_usd)
        and math.isfinite(estimated_host_cost_usd)
    ):
        raise schema.ValidationError("aggregated USD totals are not finite")

    pr_runs_unidentified = max(0, pr_runs - proposals.get("primary_runs", 0))
    coverage_gap = pr_runs_unidentified or prs_state_unknown
    prs_merged = prs_merged_unedited + prs_merged_edited
    pr_merge_rate = (
        round(prs_merged / prs_opened, schema.RATE_ROUND_DIGITS) if prs_opened > 0 and not coverage_gap else None
    )
    pr_unedited_rate = (
        round(prs_merged_unedited / prs_merged, schema.RATE_ROUND_DIGITS) if prs_merged > 0 and not coverage_gap else None
    )
    pct = triage_percentiles or {}
    med_raw = pct.get("median")
    p95_raw = pct.get("p95")
    median_triage = round(float(med_raw), schema.LATENCY_ROUND_DIGITS) if med_raw is not None else None
    p95_triage = round(float(p95_raw), schema.LATENCY_ROUND_DIGITS) if p95_raw is not None else None

    total_agent_cost = llm_cost_usd + estimated_host_cost_usd
    verified_window_usd = verified_monthly_usd * (days / schema.DAYS_PER_MONTH)
    if not (math.isfinite(total_agent_cost) and math.isfinite(verified_window_usd)):
        raise schema.ValidationError("aggregated cost or savings window is not finite")
    if total_agent_cost <= 0.0 or verified_monthly_usd <= 0.0:
        verified_roi_ratio: float | None = None
    else:
        ratio = verified_window_usd / total_agent_cost
        if not math.isfinite(ratio):
            raise schema.ValidationError("verified_roi_ratio is not finite")
        verified_roi_ratio = round(ratio, schema.RATE_ROUND_DIGITS)

    cost_coverage = (
        round(runs_with_cost / runs_total, schema.RATE_ROUND_DIGITS) if runs_total > 0 else None
    )
    cost_source = _llm_cost_source(runs_total, runs_with_cost)
    if cost_source == LLM_COST_SOURCE_ATTRIBUTED:
        roi_cost_basis = "full"
    elif cost_source == LLM_COST_SOURCE_PARTIAL:
        roi_cost_basis = "partial"
    elif cost_source == LLM_COST_SOURCE_UNATTRIBUTED and estimated_host_cost_usd > 0.0:
        roi_cost_basis = "host_only"
    else:
        roi_cost_basis = "none"

    return {
        "runs_total": runs_total,
        "runs_by_status": runs_by_status,
        "findings_total": findings_total,
        "findings_fixed": findings_fixed,
        "findings_cleared_on_review": findings_cleared_on_review,
        "prs_state_unknown": prs_state_unknown,
        "pr_runs_unidentified": pr_runs_unidentified,
        "incidents_triaged": incidents_triaged,
        "incidents_avoided": incidents_avoided,
        "median_time_to_triage_s": median_triage,
        "p95_time_to_triage_s": p95_triage,
        "prs_opened": prs_opened,
        "prs_merged_unedited": prs_merged_unedited,
        "prs_merged_edited": prs_merged_edited,
        "prs_closed": prs_closed,
        "pr_merge_rate": pr_merge_rate,
        "pr_unedited_rate": pr_unedited_rate,
        "modeled_monthly_usd": round(modeled_monthly_usd, schema.USD_ROUND_DIGITS),
        "verified_monthly_usd": round(verified_monthly_usd, schema.USD_ROUND_DIGITS),
        "llm_cost_usd": round(llm_cost_usd, schema.COST_ROUND_DIGITS),
        "runs_with_cost": runs_with_cost,
        "cost_attribution_coverage": cost_coverage,
        "llm_cost_source": cost_source,
        "roi_cost_basis": roi_cost_basis,
        "estimated_host_cost_usd": round(estimated_host_cost_usd, schema.COST_ROUND_DIGITS),
        "total_agent_cost_usd": round(total_agent_cost, schema.COST_ROUND_DIGITS),
        "verified_roi_ratio": verified_roi_ratio,
    }


def validate_window_params(days: int, host_monthly_usd: float) -> tuple[int, float]:
    """Validate rolling-window parameters."""
    valid_days = schema.validate_window_days(days, "days")
    host_cost = schema.validate_usd(host_monthly_usd, "host_monthly_usd")
    return valid_days, host_cost


def summarize_outcomes(
    store: OutcomeStore,
    *,
    days: int = DEFAULT_SUMMARY_DAYS,
    host_monthly_usd: float = DEFAULT_HOST_MONTHLY_USD,
    pack: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute a rolling-window summary across all runs and per capability."""
    days, host_monthly_usd = validate_window_params(days, host_monthly_usd)
    pack_filter = schema.validate_pack_filter(pack)
    end_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start_dt = end_dt - timedelta(days=days)
    start_iso = schema.normalize_timestamp(start_dt.isoformat(), "start")
    end_iso = schema.normalize_timestamp(end_dt.isoformat(), "end")

    agg = store.aggregate_window(start_iso, end_iso, capability=pack_filter)
    groups = agg["groups"]
    prorated_host_total = host_monthly_usd * (days / schema.DAYS_PER_MONTH)
    window_runs = agg["window_runs"]
    if pack_filter is not None:
        selected = sum(group["runs_count"] for group in groups)
        prorated_host_total *= selected / window_runs if window_runs else 0.0
    totals = _aggregate_groups(
        groups,
        days=days,
        estimated_host_cost_usd=prorated_host_total,
        proposals=agg["proposals"].get(None, {}),
        triage_percentiles=agg.get("triage_percentiles"),
    )

    grouped: dict[str, list[dict[str, Any]]] = {}
    cap_run_counts: dict[str, int] = {}
    for grp in groups:
        cap = str(grp["capability"])
        cnt = int(grp["runs_count"])
        if cnt <= 0:
            continue
        grouped.setdefault(cap, []).append(grp)
        cap_run_counts[cap] = cap_run_counts.get(cap, 0) + cnt

    total_runs = totals["runs_total"]
    triage_by_cap = agg.get("triage_percentiles_by_capability") or {}
    sorted_caps = sorted(grouped)
    evidence_info = store.summarize_evidence_digests(
        start_iso, end_iso, capabilities=sorted_caps
    )
    cap_evidence = evidence_info["by_capability"]

    by_capability: dict[str, dict[str, Any]] = {}
    for capability in sorted_caps:
        share = (cap_run_counts[capability] / total_runs) if total_runs > 0 else 0.0
        bucket = _aggregate_groups(
            grouped[capability],
            days=days,
            estimated_host_cost_usd=prorated_host_total * share,
            proposals=agg["proposals"].get(capability, {}),
            triage_percentiles=triage_by_cap.get(capability),
        )
        ev_cap = cap_evidence.get(capability) or {"run_digests": [], "receipt_sha256s": []}
        bucket.update({key: ev_cap.get(key, 0) for key in RECEIPT_COLUMNS})
        bucket["evidence_sha256"] = evidence.compute_evidence_digest(
            [capability, bucket, ev_cap["run_digests"], ev_cap["receipt_sha256s"]]
        )
        bucket["receipt_sha256s"] = list(ev_cap["receipt_sha256s"])
        by_capability[capability] = bucket

    for key in RECEIPT_COLUMNS:
        totals[key] = sum(bucket[key] for bucket in by_capability.values())
    totals["evidence_sha256"] = evidence.compute_evidence_digest(
        [
            totals,
            [
                (cap, by_capability[cap]["evidence_sha256"])
                for cap in sorted_caps
            ],
            evidence_info["runs"],
        ]
    )
    all_receipts = sorted(
        {
            digest
            for cap in sorted_caps
            for digest in by_capability[cap].get("receipt_sha256s", ())
        }
    )
    totals["receipt_sha256s"] = all_receipts[:MAX_CSV_RECEIPT_DIGESTS]

    window_out: dict[str, Any] = {
        "days": days,
        "start": start_iso,
        "end": end_iso,
        "host_monthly_usd": round(host_monthly_usd, schema.COST_ROUND_DIGITS),
    }
    if pack_filter is not None:
        window_out["pack"] = pack_filter

    summary: dict[str, Any] = {
        "schema": schema.VALUE_SUMMARY_SCHEMA,
        "configured": True,
        "generated_at": end_iso,
        "window": window_out,
        "methodology": VALUE_METHODOLOGY,
        "totals": totals,
        "by_capability": by_capability,
        "evidence": {
            "evidence_sha256": totals["evidence_sha256"],
            "runs_included": len(evidence_info["runs"]),
            "runs_total": total_runs,
            "truncated": bool(evidence_info["truncated"] or len(evidence_info["runs"]) < total_runs),
            "runs": evidence_info["runs"],
        },
    }
    summary["evidence_sha256"] = totals["evidence_sha256"]
    summary["report_sha256"] = evidence.compute_report_sha256(summary)
    return summary


def _fmt_usd(value: float, digits: int = schema.USD_ROUND_DIGITS) -> str:
    return f"${value:,.{digits}f}"


def _fmt_rate(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value * PERCENT_MULTIPLIER:.1f}%"


def _fmt_roi(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value:.2f}x"


def _fmt_seconds(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value:.1f}s"


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _safe_csv_text(text: str) -> str:
    if text and text[0] in CSV_FORMULA_PREFIXES:
        return "'" + text
    return text


def _clip_line(text: str, limit: int) -> str:
    one_line = " ".join(text.splitlines()).strip()
    if len(one_line) <= limit:
        return one_line
    return one_line[: limit - TRUNCATION_ELLIPSIS_LEN].rstrip() + TRUNCATION_ELLIPSIS


def _clip_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - TRUNCATION_ELLIPSIS_LEN].rstrip() + TRUNCATION_ELLIPSIS


def format_json(summary: dict[str, Any]) -> str:
    """Render a summary as formatted JSON."""
    return json.dumps(summary, indent=2, sort_keys=False, allow_nan=False)


def _is_unattributed_cost(totals: dict[str, Any]) -> bool:
    source = totals.get("llm_cost_source")
    if source is not None:
        return source == LLM_COST_SOURCE_UNATTRIBUTED
    return int(totals.get("runs_total", 0)) > 0 and float(totals.get("llm_cost_usd", 0.0)) == 0.0


def _is_partial_cost(totals: dict[str, Any]) -> bool:
    return totals.get("llm_cost_source") == LLM_COST_SOURCE_PARTIAL


def _summary_report_digests(summary: dict[str, Any]) -> tuple[str, str]:
    ev_digest = str(summary.get("evidence_sha256") or "")
    if not ev_digest:
        ev_block = summary.get("evidence")
        if isinstance(ev_block, dict):
            ev_digest = str(ev_block.get("evidence_sha256") or "")
    if not ev_digest:
        totals = summary.get("totals")
        if isinstance(totals, dict):
            ev_digest = str(totals.get("evidence_sha256") or "")
    if not ev_digest:
        ev_digest = evidence.compute_evidence_digest([summary.get("totals"), summary.get("by_capability")])
    report_digest = str(summary.get("report_sha256") or "")
    if not report_digest:
        report_digest = evidence.compute_report_sha256(summary)
    return ev_digest, report_digest


def _partial_label(metrics: dict[str, Any]) -> str:
    runs_with = int(metrics.get("runs_with_cost", 0))
    runs_total = int(metrics.get("runs_total", 0))
    return f"partial: {runs_with}/{runs_total} runs have token cost"


def _plain_english_takeaway(days: int, totals: dict[str, Any]) -> str:
    runs_total = int(totals["runs_total"])
    if runs_total == 0:
        return (
            f"No agent runs were recorded in the last {days} days, so there are no findings or "
            f"verified savings to report yet. Run a capability check or widen the window to review "
            f"earlier activity."
        )
    prs_opened = int(totals["prs_opened"])
    prs_merged = int(totals["prs_merged_unedited"]) + int(totals["prs_merged_edited"])
    pr_phrase = (
        f"{prs_merged} recorded merges across {prs_opened} tracked pull requests"
        if prs_opened > 0
        else "no identified pull requests"
    )
    run_word = "run" if runs_total == 1 else "runs"
    if _is_unattributed_cost(totals):
        if float(totals.get("estimated_host_cost_usd", 0.0)) <= 0.0:
            spend_phrase = (
                "with untracked LLM spend and no host baseline configured "
                "(token costs not recorded on runs)"
            )
        else:
            spend_phrase = (
                f"against {_fmt_usd(totals['total_agent_cost_usd'])} in host-only spend "
                "(token costs not recorded on runs)"
            )
    elif _is_partial_cost(totals):
        spend_phrase = (
            f"against {_fmt_usd(totals['total_agent_cost_usd'])} in partially tracked spend "
            f"({_partial_label(totals)})"
        )
    else:
        spend_phrase = f"against {_fmt_usd(totals['total_agent_cost_usd'])} in tracked spend"
    return (
        f"Over the last {days} days: {runs_total} {run_word}, {totals['findings_total']} finding observations, "
        f"{totals['findings_fixed']} verified fixes, and {pr_phrase}. "
        f"Verified savings reached {_fmt_usd(totals['verified_monthly_usd'])}/mo (separate from "
        f"{_fmt_usd(totals['modeled_monthly_usd'])}/mo in modeled estimates), {spend_phrase} "
        f"(verified ROI: {_fmt_roi(totals['verified_roi_ratio'])})."
    )


def format_markdown(summary: dict[str, Any]) -> str:
    """Render a QBR-ready Markdown report with modeled and verified savings separated."""
    window = summary["window"]
    totals = summary["totals"]
    days = window["days"]
    ev_digest, report_digest = _summary_report_digests(summary)
    unattributed = _is_unattributed_cost(totals)
    partial = _is_partial_cost(totals)
    host_zero = float(totals.get("estimated_host_cost_usd", 0.0)) <= 0.0

    if unattributed:
        llm_cost_cell = "Untracked (token costs not recorded on runs)"
        total_cost_cell = (
            "Untracked (LLM untracked; host baseline unset)"
            if host_zero
            else f"{_fmt_usd(totals['total_agent_cost_usd'])} (host only; LLM untracked)"
        )
    elif partial:
        llm_cost_cell = (
            f"{_fmt_usd(totals['llm_cost_usd'], schema.COST_ROUND_DIGITS)} "
            f"({_partial_label(totals)})"
        )
        total_cost_cell = f"{_fmt_usd(totals['total_agent_cost_usd'])} (partial LLM attribution)"
    else:
        llm_cost_cell = _fmt_usd(totals["llm_cost_usd"], schema.COST_ROUND_DIGITS)
        total_cost_cell = _fmt_usd(totals["total_agent_cost_usd"])

    roi_cell = _fmt_roi(totals["verified_roi_ratio"])
    if totals.get("verified_roi_ratio") is not None:
        if unattributed:
            roi_cell += " (host only; LLM untracked)"
        elif partial:
            roi_cell += f" ({_partial_label(totals)})"

    pack_note = f" | pack: `{_escape_md_cell(str(window['pack']))}`" if window.get("pack") else ""
    lines = [
        f"# Outcome and Value Summary (Last {days} Days)",
        "",
        _plain_english_takeaway(days, totals),
        "",
        (
            f"Window: `{window['start']}` to `{window['end']}`"
            f"{pack_note} (host baseline: {_fmt_usd(window['host_monthly_usd'])}/mo)."
        ),
        f"Report SHA-256: `{report_digest}` | Evidence SHA-256: `{ev_digest}`.",
        "Modeled monthly savings and verified monthly savings are reported separately and never summed.",
        "",
        "## Executive Totals",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Runs total | {totals['runs_total']} |",
        f"| Finding observations / verified fixes | {totals['findings_total']} / {totals['findings_fixed']} |",
        f"| Cleared on PR review | {totals['findings_cleared_on_review']} |",
        f"| Triage runs / reported incidents avoided | {totals['incidents_triaged']} / {totals['incidents_avoided']} |",
        f"| Median / P95 time to triage | {_fmt_seconds(totals['median_time_to_triage_s'])} / {_fmt_seconds(totals['p95_time_to_triage_s'])} |",
        f"| PR coverage gaps | {totals['prs_state_unknown']} linked PR(s) without state; "
        f"{totals['pr_runs_unidentified']} run(s) without PR identity |",
        f"| Distinct PRs tracked | {totals['prs_opened']} |",
        f"| PRs merged (unedited / edited) | {totals['prs_merged_unedited']} / {totals['prs_merged_edited']} |",
        f"| PRs closed | {totals['prs_closed']} |",
        f"| PR merge rate | {_fmt_rate(totals['pr_merge_rate'])} |",
        f"| PR unedited rate | {_fmt_rate(totals['pr_unedited_rate'])} |",
        f"| Modeled monthly savings (estimate) | {_fmt_usd(totals['modeled_monthly_usd'])}/mo |",
        f"| Verified monthly savings (realized) | {_fmt_usd(totals['verified_monthly_usd'])}/mo |",
        f"| LLM cost (window) | {llm_cost_cell} |",
        f"| Estimated host cost (window) | {_fmt_usd(totals['estimated_host_cost_usd'])} |",
        f"| Total agent cost (window) | {total_cost_cell} |",
        f"| Verified ROI ratio (window-aligned) | {roi_cell} |",
        "",
        "## By Capability",
        "",
        (
            "| Capability | Runs | Verified fixes / observations | PRs (Tracked/Uned/Edit/Closed) | Merge Rate | "
            "Modeled $/mo | Verified $/mo | LLM $ | Host $ | Total Cost $ | Verified ROI | "
            "Evidence SHA-256 |"
        ),
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    any_partial = partial
    for cap, metrics in summary["by_capability"].items():
        if _is_partial_cost(metrics):
            any_partial = True
        lines.append(_md_capability_row(_escape_md_cell(cap), metrics))
    lines.append(_md_capability_row("**TOTAL**", totals))
    if any_partial:
        lines.append("")
        lines.append("*Partial LLM cost attribution: not every run recorded `token_usage.cost_usd`.")

    if "proposal_activity" in summary:
        activity = summary["proposal_activity"]
        lines.extend(["", "## Confirmed proposal activity", ""])
        if activity is None:
            lines.append("Opening data unavailable.")
        else:
            states = ", ".join(f"{activity['by_state'][state]} {state}" for state in OPENING_STATES)
            lines.append(f"{activity['opened']} confirmed GitHub openings with known origin: {states}.")
            lines.append("Openings may overlap tracked PRs. They are not additional runs or verified fixes.")

    ev_block = summary.get("evidence") if isinstance(summary.get("evidence"), dict) else {}
    ev_runs = ev_block.get("runs") if isinstance(ev_block.get("runs"), list) else []
    lines.extend(
        [
            "",
            "## Evidence and Integrity",
            "",
            f"Receipt coverage: {totals['receipt_runs_sampled']}/{totals['runs_total']} runs sampled. "
            f"{evidence.receipt_note(totals)}",
            "",
            f"- `report_sha256`: `{report_digest}`",
            f"- `evidence_sha256`: `{ev_digest}`",
        ]
    )
    if ev_runs:
        lines.extend(
            [
                "",
                "| Run ID | Capability | Status | Content SHA-256 | Receipt SHA-256s |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for item in ev_runs:
            receipts = item.get("receipt_sha256s") or []
            receipt_text = ", ".join(f"`{r}`" for r in receipts[:MAX_CSV_RECEIPT_DIGESTS]) or "not recorded"
            lines.append(
                f"| `{_escape_md_cell(str(item.get('run_id', '')))}` | "
                f"`{_escape_md_cell(str(item.get('capability', '')))}` | "
                f"`{_escape_md_cell(str(item.get('status', '')))}` | "
                f"`{_escape_md_cell(str(item.get('run_content_sha256', '')))}` | "
                f"{receipt_text} |"
            )
        if ev_block.get("truncated"):
            lines.append("")
            lines.append(
                f"Showing {len(ev_runs)} of {totals['runs_total']} runs; "
                "older or additional runs remain reflected in totals and daily rollups."
            )

    lines.extend(["", f"Methodology: {summary['methodology']}"])
    return "\n".join(lines)


def _md_capability_row(label: str, m: dict[str, Any]) -> str:
    if _is_unattributed_cost(m):
        llm_cell = "Untracked"
        total_cell = (
            "Untracked"
            if float(m.get("estimated_host_cost_usd", 0.0)) <= 0.0
            else _fmt_usd(m["total_agent_cost_usd"])
        )
    elif _is_partial_cost(m):
        llm_cell = f"{_fmt_usd(m['llm_cost_usd'], schema.COST_ROUND_DIGITS)}*"
        total_cell = _fmt_usd(m["total_agent_cost_usd"])
    else:
        llm_cell = _fmt_usd(m["llm_cost_usd"], schema.COST_ROUND_DIGITS)
        total_cell = _fmt_usd(m["total_agent_cost_usd"])
    cap_ev = str(m.get("evidence_sha256") or "")
    ev_cell = f"`{cap_ev}`" if cap_ev else "N/A"
    return (
        f"| {label} | {m['runs_total']} | {m['findings_fixed']}/{m['findings_total']} | "
        f"{m['prs_opened']}/{m['prs_merged_unedited']}/{m['prs_merged_edited']}/{m['prs_closed']} | "
        f"{_fmt_rate(m['pr_merge_rate'])} | {_fmt_usd(m['modeled_monthly_usd'])} | "
        f"{_fmt_usd(m['verified_monthly_usd'])} | {llm_cell} | "
        f"{_fmt_usd(m['estimated_host_cost_usd'])} | "
        f"{total_cell} | "
        f"{_fmt_roi(m['verified_roi_ratio'])} | {ev_cell} |"
    )


def format_csv(summary: dict[str, Any]) -> str:
    """Render per-capability and totals rows as RFC 4180 CSV with SHA-256 digests."""
    ev_digest, report_digest = _summary_report_digests(summary)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for cap, metrics in summary["by_capability"].items():
        cap_ev = str(metrics.get("evidence_sha256") or "")
        writer.writerow(
            _csv_row(_safe_csv_text(cap), metrics, evidence_sha256=cap_ev, report_sha256=report_digest)
        )
    total = _csv_row(CSV_TOTAL_LABEL, summary["totals"], evidence_sha256=ev_digest, report_sha256=report_digest)
    activity = summary.get("proposal_activity")
    if activity is not None:
        total["confirmed_github_openings"] = activity["opened"]
        total.update({f"confirmed_github_{state}": activity["by_state"][state] for state in OPENING_STATES})
    writer.writerow(total)
    return buf.getvalue()


def _csv_row(
    label: str,
    m: dict[str, Any],
    *,
    evidence_sha256: str = "",
    report_sha256: str = "",
) -> dict[str, Any]:
    unattributed = _is_unattributed_cost(m)
    cost_source = str(
        m.get("llm_cost_source")
        or _llm_cost_source(int(m.get("runs_total", 0)), int(m.get("runs_with_cost", 0)))
    )
    receipts = m.get("receipt_sha256s") or []
    receipt_joined = ";".join(str(d) for d in receipts[:MAX_CSV_RECEIPT_DIGESTS])
    row: dict[str, Any] = {
        "capability": _safe_csv_text(label),
        "runs_total": m["runs_total"],
        "findings_total": m["findings_total"],
        "findings_fixed": m["findings_fixed"],
        "findings_cleared_on_review": m["findings_cleared_on_review"],
        "prs_state_unknown": m["prs_state_unknown"],
        "pr_runs_unidentified": m["pr_runs_unidentified"],
        **{key: m[key] for key in RECEIPT_COLUMNS},
        "incidents_triaged": m["incidents_triaged"],
        "incidents_avoided": m["incidents_avoided"],
        "median_time_to_triage_s": "" if m["median_time_to_triage_s"] is None else m["median_time_to_triage_s"],
        "p95_time_to_triage_s": "" if m["p95_time_to_triage_s"] is None else m["p95_time_to_triage_s"],
        "prs_opened": m["prs_opened"],
        "prs_merged_unedited": m["prs_merged_unedited"],
        "prs_merged_edited": m["prs_merged_edited"],
        "prs_closed": m["prs_closed"],
        "pr_merge_rate": "" if m["pr_merge_rate"] is None else m["pr_merge_rate"],
        "pr_unedited_rate": "" if m["pr_unedited_rate"] is None else m["pr_unedited_rate"],
        "modeled_monthly_usd": m["modeled_monthly_usd"],
        "verified_monthly_usd": m["verified_monthly_usd"],
        "llm_cost_usd": "" if unattributed else m["llm_cost_usd"],
        "runs_with_cost": int(m.get("runs_with_cost", 0)),
        "cost_attribution_coverage": (
            "" if m.get("cost_attribution_coverage") is None else m["cost_attribution_coverage"]
        ),
        "llm_cost_source": _safe_csv_text(cost_source),
        "estimated_host_cost_usd": m["estimated_host_cost_usd"],
        "total_agent_cost_usd": (
            ""
            if (unattributed and float(m.get("estimated_host_cost_usd", 0.0)) <= 0.0)
            else m["total_agent_cost_usd"]
        ),
        "verified_roi_ratio": "" if m["verified_roi_ratio"] is None else m["verified_roi_ratio"],
        "evidence_sha256": _safe_csv_text(evidence_sha256),
        "receipt_sha256s": _safe_csv_text(receipt_joined),
        "report_sha256": _safe_csv_text(report_sha256),
    }
    for status in schema.SORTED_STATUSES:
        row[f"runs_{status}"] = m["runs_by_status"].get(status, 0)
    return row


def format_card(summary: dict[str, Any]) -> dict[str, Any]:
    """Build a ``kube-agents.chat/v1`` card payload paired with plain text fallback."""
    window = summary["window"]
    totals = summary["totals"]
    days = window["days"]
    by_cap = summary["by_capability"]

    unattributed = _is_unattributed_cost(totals)
    partial = _is_partial_cost(totals)
    if unattributed:
        spend_note = (
            "untracked"
            if float(totals.get("estimated_host_cost_usd", 0.0)) <= 0.0
            else f"{_fmt_usd(totals['total_agent_cost_usd'])} (host only)"
        )
        llm_detail = "untracked"
    elif partial:
        spend_note = f"{_fmt_usd(totals['total_agent_cost_usd'])} (partial)"
        llm_detail = f"{_fmt_usd(totals['llm_cost_usd'], schema.COST_ROUND_DIGITS)} ({_partial_label(totals)})"
    else:
        spend_note = _fmt_usd(totals["total_agent_cost_usd"])
        llm_detail = _fmt_usd(totals["llm_cost_usd"], schema.COST_ROUND_DIGITS)

    headline = _clip_line(
        f"Outcome and value summary ({days}d): "
        f"{_fmt_usd(totals['verified_monthly_usd'])}/mo verified",
        CARD_HEADLINE_MAX,
    )
    note = _clip_line(
        f"{totals['runs_total']} runs across {len(by_cap)} capabilities | "
        f"ROI {_fmt_roi(totals['verified_roi_ratio'])} | "
        f"spend {spend_note}",
        CHAT_NOTE_MAX,
    )
    detail = _clip_text(
        "\n".join(
            [
                f"Modeled savings (estimate): {_fmt_usd(totals['modeled_monthly_usd'])}/mo",
                f"Verified savings (realized): {_fmt_usd(totals['verified_monthly_usd'])}/mo",
                (
                    f"Agent spend: {spend_note} "
                    f"(LLM {llm_detail}, "
                    f"host {_fmt_usd(totals['estimated_host_cost_usd'], schema.COST_ROUND_DIGITS)})"
                ),
                (
                    f"PRs: {totals['prs_opened']} tracked, {totals['prs_state_unknown']} unknown state, "
                    f"{totals['prs_merged_unedited']} merged unedited, "
                    f"{totals['prs_merged_edited']} merged edited, "
                    f"{totals['prs_closed']} closed "
                    f"(merge rate {_fmt_rate(totals['pr_merge_rate'])})"
                ),
            ]
        ),
        CARD_DETAIL_MAX,
    )

    chat: dict[str, Any] = {
        "schema": schema.CHAT_SCHEMA,
        "headline": headline,
        "note": note,
        "detail": detail,
        "mark": {"ask": CARD_MARK_ASK, "settle": CARD_MARK_SETTLE},
    }
    errors = totals["runs_by_status"].get(schema.STATUS_ERROR, 0)
    reverted = totals["runs_by_status"].get(schema.STATUS_REVERTED, 0)
    if errors > 0 or reverted > 0:
        chat["tone"] = CARD_TONE_ATTENTION
    elif totals["runs_total"] > 0:
        chat["tone"] = CARD_TONE_SUCCESS

    rows: list[dict[str, str]] = []
    cap_items = sorted(by_cap.items(), key=lambda pair: (-pair[1]["runs_total"], pair[0]))
    for cap, metrics in cap_items[:CARD_ROWS_MAX]:
        row_entry: dict[str, str] = {
            "text": _clip_line(
                f"{cap}: {metrics['runs_total']} runs, "
                f"{_fmt_usd(metrics['verified_monthly_usd'])}/mo verified",
                CARD_ROW_TEXT_MAX,
            ),
            "detail": _clip_line(
                f"modeled {_fmt_usd(metrics['modeled_monthly_usd'])}/mo | "
                f"cost {_fmt_usd(metrics['total_agent_cost_usd'])} | "
                f"merge {_fmt_rate(metrics['pr_merge_rate'])}",
                CARD_ROW_DETAIL_MAX,
            ),
        }
        if metrics["runs_by_status"].get(schema.STATUS_ERROR, 0) > 0:
            row_entry["severity"] = "warning"
        rows.append(row_entry)
    if rows:
        chat["rows"] = rows

    after_lines = [
        _clip_line(
            "Modeled and verified savings are never merged. Reverted runs are excluded from verified savings.",
            CARD_AFTER_LINE_MAX,
        )
    ]
    if len(cap_items) > CARD_ROWS_MAX:
        after_lines.append(
            _clip_line(
                f"{len(cap_items) - CARD_ROWS_MAX} additional capabilities omitted from rows.",
                CARD_AFTER_LINE_MAX,
            )
        )
    chat["after"] = after_lines[:CARD_AFTER_MAX]

    if cap_items:
        table_columns = ["Capability", "Runs", "Modeled/mo", "Verified/mo", "Cost", "ROI"]
        table_rows = [
            [
                _clip_line(cap, CARD_TABLE_CELL_MAX),
                str(metrics["runs_total"]),
                _fmt_usd(metrics["modeled_monthly_usd"]),
                _fmt_usd(metrics["verified_monthly_usd"]),
                _fmt_usd(metrics["total_agent_cost_usd"]),
                _fmt_roi(metrics["verified_roi_ratio"]),
            ]
            for cap, metrics in cap_items[:CARD_TABLE_ROWS_MAX]
        ]
        chat["fold"] = {
            "title": _clip_line("By capability", CARD_FOLD_TITLE_MAX),
            "table": {"columns": table_columns, "rows": table_rows},
        }

    text_lines = [
        headline,
        note,
        detail,
        "Modeled and verified savings are tracked separately and never summed.",
    ]
    for cap, metrics in cap_items:
        text_lines.append(
            f"- {cap}: runs={metrics['runs_total']}, "
            f"modeled={_fmt_usd(metrics['modeled_monthly_usd'])}/mo, "
            f"verified={_fmt_usd(metrics['verified_monthly_usd'])}/mo, "
            f"cost={_fmt_usd(metrics['total_agent_cost_usd'])}, "
            f"roi={_fmt_roi(metrics['verified_roi_ratio'])}"
        )
    return {"chat": chat, "text": "\n".join(text_lines)}
