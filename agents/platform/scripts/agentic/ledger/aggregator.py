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
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

from . import schema
from .store import OutcomeStore

DEFAULT_SUMMARY_DAYS = 30
DEFAULT_HOST_MONTHLY_USD = 0.0
PERCENTILE_95 = 0.95
PERCENT_MULTIPLIER = 100.0
CSV_TOTAL_LABEL = "TOTAL"
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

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
    "Reverted runs are excluded from verified_monthly_usd. "
    "Non-mutating PR-gate reviews (trigger_kind=pr) are excluded from prs_opened and PR merge rates. "
    "pr_merge_rate = prs_merged / prs_opened; pr_unedited_rate = prs_merged_unedited / prs_merged. "
    "Per-capability host cost is prorated by run share."
)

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
    "estimated_host_cost_usd",
    "total_agent_cost_usd",
    "verified_roi_ratio",
)


def _nearest_rank_percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


def _aggregate_bucket(
    rows: list[dict[str, Any]],
    *,
    days: int,
    estimated_host_cost_usd: float,
) -> dict[str, Any]:
    runs_by_status = {status: 0 for status in schema.SORTED_STATUSES}
    findings_total = 0
    findings_fixed = 0
    incidents_triaged = 0
    incidents_avoided = 0
    triage_samples: list[float] = []
    prs_opened = 0
    prs_merged_unedited = 0
    prs_merged_edited = 0
    prs_closed = 0
    modeled_monthly_usd = 0.0
    verified_monthly_usd = 0.0
    llm_cost_usd = 0.0

    for row in rows:
        status = str(row["status"])
        if status in runs_by_status:
            runs_by_status[status] += 1
        findings_total += int(row["findings_count"])
        findings_fixed += int(row["findings_fixed"])
        incidents_avoided += int(row["incidents_avoided"])
        triage = row["time_to_triage_s"]
        if triage is not None:
            triage_samples.append(float(triage))
        if (
            row["trigger_kind"] == schema.TRIGGER_EVENT
            or row["capability_kind"] == schema.CAPABILITY_KIND_RESPONDER
            or triage is not None
        ):
            incidents_triaged += 1
        pr_state = str(row["pr_state"])
        is_pr_review = row["trigger_kind"] == schema.TRIGGER_PR and not str(
            row["run_id"]
        ).startswith("legacy-postmerge-")
        if pr_state != schema.PR_STATE_NONE and not is_pr_review:
            prs_opened += 1
            if pr_state == schema.PR_STATE_MERGED:
                if int(row["pr_edited_by_human"]):
                    prs_merged_edited += 1
                else:
                    prs_merged_unedited += 1
            elif pr_state == schema.PR_STATE_CLOSED:
                prs_closed += 1
        modeled_monthly_usd += float(row["modeled_monthly_usd"])
        if status != schema.STATUS_REVERTED:
            verified_monthly_usd += float(row["verified_monthly_usd"])
        llm_cost_usd += float(row["token_cost_usd"])

    runs_total = len(rows)
    prs_merged = prs_merged_unedited + prs_merged_edited
    pr_merge_rate = (
        round(prs_merged / prs_opened, schema.RATE_ROUND_DIGITS) if prs_opened > 0 else None
    )
    pr_unedited_rate = (
        round(prs_merged_unedited / prs_merged, schema.RATE_ROUND_DIGITS) if prs_merged > 0 else None
    )
    median_triage = (
        round(float(statistics.median(triage_samples)), schema.LATENCY_ROUND_DIGITS)
        if triage_samples
        else None
    )
    p95_raw = _nearest_rank_percentile(triage_samples, PERCENTILE_95)
    p95_triage = round(p95_raw, schema.LATENCY_ROUND_DIGITS) if p95_raw is not None else None

    total_agent_cost = llm_cost_usd + estimated_host_cost_usd
    verified_window_usd = verified_monthly_usd * (days / schema.DAYS_PER_MONTH)
    if total_agent_cost <= 0.0 or verified_monthly_usd <= 0.0:
        verified_roi_ratio: float | None = None
    else:
        verified_roi_ratio = round(verified_window_usd / total_agent_cost, schema.RATE_ROUND_DIGITS)

    return {
        "runs_total": runs_total,
        "runs_by_status": runs_by_status,
        "findings_total": findings_total,
        "findings_fixed": findings_fixed,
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
        "estimated_host_cost_usd": round(estimated_host_cost_usd, schema.COST_ROUND_DIGITS),
        "total_agent_cost_usd": round(total_agent_cost, schema.COST_ROUND_DIGITS),
        "verified_roi_ratio": verified_roi_ratio,
    }


def validate_window_params(days: int, host_monthly_usd: float) -> tuple[int, float]:
    """Validate rolling-window parameters."""
    if isinstance(days, bool) or not isinstance(days, int):
        raise schema.ValidationError("days must be an integer")
    if days < schema.MIN_WINDOW_DAYS or days > schema.MAX_WINDOW_DAYS:
        raise schema.ValidationError(
            f"days must be between {schema.MIN_WINDOW_DAYS} and {schema.MAX_WINDOW_DAYS}"
        )
    if isinstance(host_monthly_usd, bool) or not isinstance(host_monthly_usd, (int, float)):
        raise schema.ValidationError("host_monthly_usd must be a number")
    host_cost = float(host_monthly_usd)
    if not math.isfinite(host_cost) or host_cost < 0.0:
        raise schema.ValidationError("host_monthly_usd must be a finite non-negative number")
    return days, host_cost


def summarize_outcomes(
    store: OutcomeStore,
    *,
    days: int = DEFAULT_SUMMARY_DAYS,
    host_monthly_usd: float = DEFAULT_HOST_MONTHLY_USD,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute a rolling-window summary across all runs and per capability."""
    days, host_monthly_usd = validate_window_params(days, host_monthly_usd)
    end_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start_dt = end_dt - timedelta(days=days)
    start_iso = start_dt.strftime(schema.UTC_ISO_FORMAT)
    end_iso = end_dt.strftime(schema.UTC_ISO_FORMAT)

    rows = store.query_window(start_iso, end_iso)
    prorated_host_total = host_monthly_usd * (days / schema.DAYS_PER_MONTH)
    totals = _aggregate_bucket(rows, days=days, estimated_host_cost_usd=prorated_host_total)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["capability"]), []).append(row)

    total_runs = len(rows)
    by_capability: dict[str, dict[str, Any]] = {}
    for capability in sorted(grouped):
        cap_rows = grouped[capability]
        share = (len(cap_rows) / total_runs) if total_runs > 0 else 0.0
        by_capability[capability] = _aggregate_bucket(
            cap_rows,
            days=days,
            estimated_host_cost_usd=prorated_host_total * share,
        )

    return {
        "schema": schema.VALUE_SUMMARY_SCHEMA,
        "configured": True,
        "generated_at": end_iso,
        "window": {
            "days": days,
            "start": start_iso,
            "end": end_iso,
            "host_monthly_usd": round(host_monthly_usd, schema.COST_ROUND_DIGITS),
        },
        "methodology": VALUE_METHODOLOGY,
        "totals": totals,
        "by_capability": by_capability,
    }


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
    return json.dumps(summary, indent=2, sort_keys=False)


def format_markdown(summary: dict[str, Any]) -> str:
    """Render a QBR-ready Markdown report with modeled and verified savings separated."""
    window = summary["window"]
    totals = summary["totals"]
    days = window["days"]
    lines = [
        f"# Outcome and Value Summary (Last {days} Days)",
        "",
        f"Window: `{window['start']}` to `{window['end']}` (host baseline: {_fmt_usd(window['host_monthly_usd'])}/mo).",
        "Modeled monthly savings and verified monthly savings are reported separately and never summed.",
        "",
        "## Executive Totals",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Runs total | {totals['runs_total']} |",
        f"| Findings found / fixed | {totals['findings_total']} / {totals['findings_fixed']} |",
        f"| Incidents triaged / avoided | {totals['incidents_triaged']} / {totals['incidents_avoided']} |",
        f"| Median / P95 time to triage | {_fmt_seconds(totals['median_time_to_triage_s'])} / {_fmt_seconds(totals['p95_time_to_triage_s'])} |",
        f"| PRs opened | {totals['prs_opened']} |",
        f"| PRs merged (unedited / edited) | {totals['prs_merged_unedited']} / {totals['prs_merged_edited']} |",
        f"| PRs closed | {totals['prs_closed']} |",
        f"| PR merge rate | {_fmt_rate(totals['pr_merge_rate'])} |",
        f"| PR unedited rate | {_fmt_rate(totals['pr_unedited_rate'])} |",
        f"| Modeled monthly savings (estimate) | {_fmt_usd(totals['modeled_monthly_usd'])}/mo |",
        f"| Verified monthly savings (realized) | {_fmt_usd(totals['verified_monthly_usd'])}/mo |",
        f"| LLM cost (window) | {_fmt_usd(totals['llm_cost_usd'], schema.COST_ROUND_DIGITS)} |",
        f"| Estimated host cost (window) | {_fmt_usd(totals['estimated_host_cost_usd'], schema.COST_ROUND_DIGITS)} |",
        f"| Total agent cost (window) | {_fmt_usd(totals['total_agent_cost_usd'], schema.COST_ROUND_DIGITS)} |",
        f"| Verified ROI ratio (window-aligned) | {_fmt_roi(totals['verified_roi_ratio'])} |",
        "",
        "## By Capability",
        "",
        (
            "| Capability | Runs | Findings (Fix/Tot) | PRs (Uned/Edit/Closed) | Merge Rate | "
            "Modeled $/mo | Verified $/mo | LLM $ | Host $ | Total Cost $ | Verified ROI |"
        ),
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for cap, metrics in summary["by_capability"].items():
        lines.append(_md_capability_row(_escape_md_cell(cap), metrics))
    lines.append(_md_capability_row("**TOTAL**", totals))
    lines.extend(["", f"Methodology: {summary['methodology']}"])
    return "\n".join(lines)


def _md_capability_row(label: str, m: dict[str, Any]) -> str:
    return (
        f"| {label} | {m['runs_total']} | {m['findings_fixed']}/{m['findings_total']} | "
        f"{m['prs_merged_unedited']}/{m['prs_merged_edited']}/{m['prs_closed']} | "
        f"{_fmt_rate(m['pr_merge_rate'])} | {_fmt_usd(m['modeled_monthly_usd'])} | "
        f"{_fmt_usd(m['verified_monthly_usd'])} | {_fmt_usd(m['llm_cost_usd'], schema.COST_ROUND_DIGITS)} | "
        f"{_fmt_usd(m['estimated_host_cost_usd'], schema.COST_ROUND_DIGITS)} | "
        f"{_fmt_usd(m['total_agent_cost_usd'], schema.COST_ROUND_DIGITS)} | "
        f"{_fmt_roi(m['verified_roi_ratio'])} |"
    )


def format_csv(summary: dict[str, Any]) -> str:
    """Render per-capability and totals rows as RFC 4180 CSV."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for cap, metrics in summary["by_capability"].items():
        writer.writerow(_csv_row(_safe_csv_text(cap), metrics))
    writer.writerow(_csv_row(CSV_TOTAL_LABEL, summary["totals"]))
    return buf.getvalue()


def _csv_row(label: str, m: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {
        "capability": label,
        "runs_total": m["runs_total"],
        "findings_total": m["findings_total"],
        "findings_fixed": m["findings_fixed"],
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
        "llm_cost_usd": m["llm_cost_usd"],
        "estimated_host_cost_usd": m["estimated_host_cost_usd"],
        "total_agent_cost_usd": m["total_agent_cost_usd"],
        "verified_roi_ratio": "" if m["verified_roi_ratio"] is None else m["verified_roi_ratio"],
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

    headline = _clip_line(
        f"Outcome and value summary ({days}d): "
        f"{_fmt_usd(totals['verified_monthly_usd'])}/mo verified",
        CARD_HEADLINE_MAX,
    )
    note = _clip_line(
        f"{totals['runs_total']} runs across {len(by_cap)} capabilities | "
        f"ROI {_fmt_roi(totals['verified_roi_ratio'])} | "
        f"spend {_fmt_usd(totals['total_agent_cost_usd'])}",
        CHAT_NOTE_MAX,
    )
    detail = _clip_text(
        "\n".join(
            [
                f"Modeled savings (estimate): {_fmt_usd(totals['modeled_monthly_usd'])}/mo",
                f"Verified savings (realized): {_fmt_usd(totals['verified_monthly_usd'])}/mo",
                (
                    f"Agent spend: {_fmt_usd(totals['total_agent_cost_usd'])} "
                    f"(LLM {_fmt_usd(totals['llm_cost_usd'], schema.COST_ROUND_DIGITS)}, "
                    f"host {_fmt_usd(totals['estimated_host_cost_usd'], schema.COST_ROUND_DIGITS)})"
                ),
                (
                    f"PRs: {totals['prs_opened']} opened, "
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
