"""Read-only capability refinement detector and criteria PR draft generator.

Inspects rolling-window outcomes to flag capabilities with elevated PR close
rate, human edit rate, error rate, or repeated identical unresolved findings.
Outputs structured proposals and suggested ``.kube-agents/criteria/<pack>.yaml``
patches without ever mutating skills or criteria files on disk.
"""

from __future__ import annotations

import difflib
import math
from datetime import datetime
from typing import Any

import yaml

from . import aggregator, evidence, schema
from .store import OutcomeStore

DEFAULT_REFINEMENT_DAYS = 30
MAX_RAW_WINDOW_DAYS = schema.MAX_RAW_WINDOW_DAYS
DEFAULT_MIN_RUNS = 5
DEFAULT_MAX_CLOSE_RATE = 0.4
DEFAULT_MAX_EDIT_RATE = 0.5
DEFAULT_MAX_ERROR_RATE = 0.25
DEFAULT_MIN_REPEATED_FINDINGS = 3
MAX_REPEATED_FINDINGS_REPORTED = 10
MAX_SAMPLE_RUN_IDS = 10
HIGH_SEVERITY_TRIGGER_COUNT = 2
HIGH_SEVERITY_ERROR_RATE = 0.5
PERCENT_MULTIPLIER = 100.0
MIN_RATE = 0.0
MAX_RATE = 1.0
MAX_SUGGESTED_FINDINGS_CAP = 20
CRITERIA_DIR_PREFIX = ".kube-agents/criteria"
CRITERIA_SCHEMA_VERSION = 1

TRIGGER_HIGH_CLOSE_RATE = "high_pr_close_rate"
TRIGGER_HIGH_EDIT_RATE = "high_human_edit_rate"
TRIGGER_HIGH_ERROR_RATE = "high_error_rate"
TRIGGER_REPEATED_FINDINGS = "repeated_unresolved_findings"

_FALLBACK_TRIGGER_LABELS = {
    TRIGGER_HIGH_CLOSE_RATE: "high PR close rate",
    TRIGGER_HIGH_EDIT_RATE: "frequent manual edits on merged PRs",
    TRIGGER_HIGH_ERROR_RATE: "elevated run error rate",
    TRIGGER_REPEATED_FINDINGS: "repeated unresolved findings",
}


def _load_formatting() -> Any:
    try:
        from agentic import formatting  # type: ignore[import-not-found]

        return formatting
    except ImportError:
        return None


def _friendly_capability_name(capability: str) -> str:
    fmt = _load_formatting()
    fn = getattr(fmt, "friendly_capability_name", None) if fmt is not None else None
    if callable(fn):
        return str(fn(capability))
    return capability.replace("-", " ").replace("_", " ").strip().title() or capability


def _format_trigger_label(code: str) -> str:
    fmt = _load_formatting()
    fn = getattr(fmt, "format_refinement_trigger", None) if fmt is not None else None
    if callable(fn):
        return str(fn(code))
    labels = getattr(fmt, "REFINEMENT_TRIGGER_LABELS", None) if fmt is not None else None
    if isinstance(labels, dict) and code in labels:
        return str(labels[code])
    return _FALLBACK_TRIGGER_LABELS.get(code, code.replace("_", " "))


def _render_details(summary: str, body: str) -> str:
    fmt = _load_formatting()
    fn = getattr(fmt, "render_details", None) if fmt is not None else None
    if callable(fn):
        return str(fn(summary, body))
    safe_summary = summary.replace("<", "&lt;").replace(">", "&gt;")
    return f"<details>\n<summary>{safe_summary}</summary>\n\n{body.strip()}\n\n</details>"


def _validate_rate(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise schema.ValidationError(f"{name} must be a number")
    rate = float(value)
    if not math.isfinite(rate) or rate < MIN_RATE or rate > MAX_RATE:
        raise schema.ValidationError(f"{name} must be between {MIN_RATE} and {MAX_RATE}")
    return rate


def _validate_positive_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise schema.ValidationError(f"{name} must be an integer >= 1")
    return value


def _build_criteria_overlay(
    capability: str,
    trigger_codes: set[str],
    repeated: list[dict[str, Any]],
) -> dict[str, Any]:
    criteria: dict[str, Any] = {}
    notes: list[str] = []
    if TRIGGER_HIGH_CLOSE_RATE in trigger_codes:
        criteria["severity_floor"] = "critical"
        criteria["include_informational"] = False
        criteria["max_findings"] = MAX_SUGGESTED_FINDINGS_CAP
        notes.append("Raised severity_floor to reduce closed/declined pull requests.")
    if TRIGGER_HIGH_EDIT_RATE in trigger_codes:
        criteria["require_human_review"] = True
        criteria["automerge_eligible"] = False
        notes.append("Disabled automatic merge eligibility while PR edits remain frequent.")
    if TRIGGER_HIGH_ERROR_RATE in trigger_codes:
        criteria["max_findings"] = MAX_SUGGESTED_FINDINGS_CAP
        notes.append("Review command timeout and scope settings for frequent run errors.")
    if TRIGGER_REPEATED_FINDINGS in trigger_codes and repeated:
        criteria["review_repeated_finding_keys"] = [
            entry["finding_key"] for entry in repeated[:MAX_REPEATED_FINDINGS_REPORTED]
        ]
        notes.append(
            "Explicitly confirm whether repeated unresolved findings belong in intent.yaml exceptions."
        )
    return {
        "schema": "kube-agents.criteria-overlay/v1",
        "version": CRITERIA_SCHEMA_VERSION,
        "capability": capability,
        "criteria": criteria,
        "notes": notes,
    }


def _build_unified_patch(target_path: str, yaml_text: str) -> str:
    after_lines = yaml_text.splitlines(keepends=True)
    diff = difflib.unified_diff(
        [],
        after_lines,
        fromfile="/dev/null",
        tofile=f"b/{target_path}",
    )
    return "".join(diff)


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value * PERCENT_MULTIPLIER:.1f}%"


def _build_pr_body(
    capability: str,
    window_days: int,
    metrics: dict[str, Any],
    triggers: list[dict[str, Any]],
    repeated: list[dict[str, Any]],
    target_path: str,
    yaml_text: str,
) -> str:
    friendly = _friendly_capability_name(capability)
    lines = [
        (
            f"This PR proposes tighter threshold rules (a criteria overlay at `{target_path}`) "
            f"for **{friendly}** based on the last {window_days} days of runs so it opens fewer "
            f"noisy pull requests and surfaces higher-signal work."
        ),
        "",
        "## Why this matters",
        "",
    ]
    for item in triggers:
        label = _format_trigger_label(str(item["code"]))
        lines.append(f"- **{label[:1].upper() + label[1:]}:** {item['detail']}")
    if repeated:
        lines.extend(["", "## Repeated unresolved findings", ""])
        for entry in repeated:
            lines.append(f"- `{entry['finding_key']}` ({entry['occurrences']} runs)")
    lines.extend(
        [
            "",
            "## Risk and rollback",
            "",
            (
                f"- **Risk:** Low. This only adjusts threshold settings for `{capability}` "
                "and does not weaken `red_lines` or modify running clusters directly."
            ),
            "- **Rollback:** Revert this PR to restore default thresholds.",
            "",
            "## Review checklist",
            "",
            "- [ ] Confirm the tighter thresholds reduce noise without hiding real issues.",
            "- [ ] Confirm no `red_lines` or locked bounds are weakened.",
            "- [ ] Run `python3 -m agentic.capabilities validate` before merging.",
        ]
    )

    metrics_lines = [
        f"Capability slug: `{capability}`",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Runs evaluated | {metrics['runs_total']} |",
        f"| Error runs | {metrics['error_runs']} ({_fmt_pct(metrics['error_rate'])}) |",
        f"| Distinct PRs tracked | {metrics['prs_opened']} |",
        f"| PRs closed | {metrics['prs_closed']} ({_fmt_pct(metrics['pr_close_rate'])}) |",
        f"| PRs merged (edited / total) | {metrics['prs_merged_edited']} / {metrics['prs_merged']} ({_fmt_pct(metrics['pr_edit_rate'])}) |",
        f"| Repeated unresolved findings | {metrics['repeated_unresolved_count']} |",
        "",
        "Trigger codes:",
    ]
    for item in triggers:
        metrics_lines.append(f"- `{item['code']}`: {item['detail']}")

    yaml_block = evidence.markdown_code_fence(yaml_text.rstrip(), "yaml")
    sections = [
        "\n".join(lines),
        _render_details(f"Observed metrics (last {window_days} days)", "\n".join(metrics_lines)),
        _render_details(f"Suggested overlay YAML ({target_path})", yaml_block),
    ]
    return "\n\n".join(sections)


def detect_refinements(
    store: OutcomeStore,
    *,
    days: int = DEFAULT_REFINEMENT_DAYS,
    min_runs: int = DEFAULT_MIN_RUNS,
    max_close_rate: float = DEFAULT_MAX_CLOSE_RATE,
    max_edit_rate: float = DEFAULT_MAX_EDIT_RATE,
    max_error_rate: float = DEFAULT_MAX_ERROR_RATE,
    min_repeated_findings: int = DEFAULT_MIN_REPEATED_FINDINGS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Detect capabilities needing criteria refinement over the rolling window."""
    days, _ = aggregator.validate_window_params(days, aggregator.DEFAULT_HOST_MONTHLY_USD)
    days = min(days, MAX_RAW_WINDOW_DAYS)
    min_runs = _validate_positive_int(min_runs, "min_runs")
    min_repeated_findings = _validate_positive_int(min_repeated_findings, "min_repeated_findings")
    max_close_rate = _validate_rate(max_close_rate, "max_close_rate")
    max_edit_rate = _validate_rate(max_edit_rate, "max_edit_rate")
    max_error_rate = _validate_rate(max_error_rate, "max_error_rate")

    summary = aggregator.summarize_outcomes(store, days=days, now=now)
    window = summary["window"]
    repeated_map = store.query_repeated_findings_sql(
        window["start"],
        window["end"],
        min_occurrences=min_repeated_findings,
        limit_per_capability=MAX_REPEATED_FINDINGS_REPORTED,
        max_sample_run_ids=MAX_SAMPLE_RUN_IDS,
    )

    proposals: list[dict[str, Any]] = []
    evaluated = 0
    skipped_low_runs = 0

    for capability, bucket in sorted(summary["by_capability"].items()):
        runs_total = bucket["runs_total"]
        if runs_total < min_runs:
            skipped_low_runs += 1
            continue
        evaluated += 1

        error_runs = bucket["runs_by_status"].get(schema.STATUS_ERROR, 0)
        error_rate = round(error_runs / runs_total, schema.RATE_ROUND_DIGITS)
        prs_opened = bucket["prs_opened"]
        prs_closed = bucket["prs_closed"]
        prs_merged_edited = bucket["prs_merged_edited"]
        prs_merged = bucket["prs_merged_unedited"] + prs_merged_edited
        # Do not recommend policy changes from incomplete PR lifecycle data.
        complete = not (bucket["prs_state_unknown"] or bucket["pr_runs_unidentified"])
        pr_close_rate = (
            round(prs_closed / prs_opened, schema.RATE_ROUND_DIGITS) if complete and prs_opened > 0 else None
        )
        pr_edit_rate = (
            round(prs_merged_edited / prs_merged, schema.RATE_ROUND_DIGITS)
            if complete and prs_merged > 0
            else None
        )

        repeated = [
            {
                "finding_key": str(entry["finding_key"]),
                "occurrences": int(entry["occurrences"]),
                "run_ids": list(entry["run_ids"])[:MAX_SAMPLE_RUN_IDS],
            }
            for entry in repeated_map.get(capability, [])[:MAX_REPEATED_FINDINGS_REPORTED]
        ]

        triggers: list[dict[str, Any]] = []
        if pr_close_rate is not None and pr_close_rate > max_close_rate:
            triggers.append(
                {
                    "code": TRIGGER_HIGH_CLOSE_RATE,
                    "value": pr_close_rate,
                    "threshold": max_close_rate,
                    "detail": (
                        f"PR close rate {_fmt_pct(pr_close_rate)} ({prs_closed}/{prs_opened}) "
                        f"exceeds threshold {_fmt_pct(max_close_rate)}."
                    ),
                }
            )
        if pr_edit_rate is not None and pr_edit_rate > max_edit_rate:
            triggers.append(
                {
                    "code": TRIGGER_HIGH_EDIT_RATE,
                    "value": pr_edit_rate,
                    "threshold": max_edit_rate,
                    "detail": (
                        f"Human edit rate {_fmt_pct(pr_edit_rate)} ({prs_merged_edited}/{prs_merged}) "
                        f"exceeds threshold {_fmt_pct(max_edit_rate)}."
                    ),
                }
            )
        if error_rate > max_error_rate:
            triggers.append(
                {
                    "code": TRIGGER_HIGH_ERROR_RATE,
                    "value": error_rate,
                    "threshold": max_error_rate,
                    "detail": (
                        f"Error rate {_fmt_pct(error_rate)} ({error_runs}/{runs_total}) "
                        f"exceeds threshold {_fmt_pct(max_error_rate)}."
                    ),
                }
            )
        if repeated:
            triggers.append(
                {
                    "code": TRIGGER_REPEATED_FINDINGS,
                    "value": len(repeated),
                    "threshold": min_repeated_findings,
                    "detail": (
                        f"{len(repeated)} unresolved finding(s) repeated at least "
                        f"{min_repeated_findings} times in the window."
                    ),
                }
            )

        if not triggers:
            continue

        trigger_codes = {item["code"] for item in triggers}
        metrics = {
            "runs_total": runs_total,
            "error_runs": error_runs,
            "error_rate": error_rate,
            "prs_opened": prs_opened,
            "prs_merged": prs_merged,
            "prs_merged_edited": prs_merged_edited,
            "prs_closed": prs_closed,
            "pr_close_rate": pr_close_rate,
            "pr_edit_rate": pr_edit_rate,
            "repeated_unresolved_count": len(repeated),
        }
        pack_stem = schema.sanitize_pack_filename(capability)
        target_path = f"{CRITERIA_DIR_PREFIX}/{pack_stem}.yaml"
        overlay = _build_criteria_overlay(capability, trigger_codes, repeated)
        yaml_text = yaml.safe_dump(overlay, sort_keys=False, default_flow_style=False)
        patch_text = _build_unified_patch(target_path, yaml_text)
        severity = (
            "high"
            if len(triggers) >= HIGH_SEVERITY_TRIGGER_COUNT or error_rate > HIGH_SEVERITY_ERROR_RATE
            else "medium"
        )
        friendly_name = _friendly_capability_name(capability)
        top_reason = _format_trigger_label(str(triggers[0]["code"]))
        proposals.append(
            {
                "capability": capability,
                "severity": severity,
                "metrics": metrics,
                "triggers": triggers,
                "repeated_findings": repeated,
                "target_criteria_path": target_path,
                "suggested_criteria_yaml": yaml_text,
                "suggested_criteria_patch": patch_text,
                "pr_title": f"Tighten {friendly_name} rules ({top_reason})",
                "pr_body_markdown": _build_pr_body(
                    capability,
                    days,
                    metrics,
                    triggers,
                    repeated,
                    target_path,
                    yaml_text,
                ),
            }
        )

    return {
        "schema": schema.REFINEMENT_SCHEMA,
        "generated_at": summary["generated_at"],
        "window_days": days,
        "thresholds": {
            "min_runs": min_runs,
            "max_close_rate": max_close_rate,
            "max_edit_rate": max_edit_rate,
            "max_error_rate": max_error_rate,
            "min_repeated_findings": min_repeated_findings,
        },
        "capabilities_evaluated": evaluated,
        "capabilities_skipped_low_runs": skipped_low_runs,
        "proposals": proposals,
    }


def format_refinements_markdown(report: dict[str, Any]) -> str:
    """Render refinement proposals as Markdown."""
    lines = [
        f"# Capability Refinement Proposals (Last {report['window_days']} Days)",
        "",
        (
            f"Evaluated: {report['capabilities_evaluated']} | "
            f"Skipped (< {report['thresholds']['min_runs']} runs): "
            f"{report['capabilities_skipped_low_runs']} | "
            f"Proposals: {len(report['proposals'])}"
        ),
        "",
    ]
    if not report["proposals"]:
        lines.append("No capabilities exceeded refinement thresholds.")
        return "\n".join(lines)
    for proposal in report["proposals"]:
        lines.extend(
            [
                f"## `{proposal['capability']}` ({proposal['severity']})",
                "",
                f"Suggested PR title: `{proposal['pr_title']}`",
                f"Target overlay: `{proposal['target_criteria_path']}`",
                "",
            ]
        )
        for item in proposal["triggers"]:
            lines.append(f"- `{item['code']}`: {item['detail']}")
        lines.extend(
            [
                "",
                "```diff",
                proposal["suggested_criteria_patch"].rstrip("\n"),
                "```",
                "",
            ]
        )
    return "\n".join(lines).rstrip("\n")
