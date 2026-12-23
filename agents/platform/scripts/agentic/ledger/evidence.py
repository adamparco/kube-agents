"""CAB and audit-ready evidence packet builder and integrity verifier.

Packages a stored ``kube-agents.outcome/v1`` record with command receipts,
separate modeled and verified impact blocks, and a deterministic SHA-256
integrity digest (``packet_sha256``).
"""

from __future__ import annotations

import hmac
import re
from typing import Any, Sequence

from . import schema

PACKET_DIGEST_KEY = "packet_sha256"
CONTENT_DIGEST_KEY = "run_content_sha256"
REPORT_DIGEST_KEY = "report_sha256"
EVIDENCE_DIGEST_KEY = "evidence_sha256"
GENERATED_AT_KEY = "generated_at"
BACKTICK_RUN_RE = re.compile(r"`+")
MODELED_NOTE = "Pre-verification estimate; never merged with verified savings."
VERIFIED_NOTE = "Post-verification realized impact; never merged with modeled savings."


def compute_packet_sha256(packet: dict[str, Any]) -> str:
    """Compute the canonical SHA-256 hex digest of an evidence packet body."""
    body = {key: value for key, value in packet.items() if key != PACKET_DIGEST_KEY}
    return schema.sha256_hex(schema.canonical_json(body))


def compute_content_sha256(packet: dict[str, Any]) -> str:
    """Compute a stable SHA-256 digest of the run content, excluding ``generated_at``."""
    excluded = {PACKET_DIGEST_KEY, CONTENT_DIGEST_KEY, GENERATED_AT_KEY}
    body = {key: value for key, value in packet.items() if key not in excluded}
    return schema.sha256_hex(schema.canonical_json(body))


def compute_report_sha256(summary: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest of a value summary payload."""
    excluded = {REPORT_DIGEST_KEY, GENERATED_AT_KEY}
    body = {key: value for key, value in summary.items() if key not in excluded}
    return schema.sha256_hex(schema.canonical_json(body))


def compute_evidence_digest(entries: Sequence[Any]) -> str:
    """Compute a deterministic SHA-256 digest over ordered evidence items."""
    return schema.sha256_hex(schema.canonical_json(list(entries)))


def markdown_code_fence(text: str, lang: str = "") -> str:
    """Wrap ``text`` in a backtick fence longer than any run contained in ``text``."""
    longest = max((len(match.group(0)) for match in BACKTICK_RUN_RE.finditer(text)), default=0)
    fence = "`" * max(3, longest + 1)
    safe_body = text.replace("</details>", "<\\/details>").replace("</DETAILS>", "<\\/DETAILS>")
    return f"{fence}{lang}\n{safe_body}\n{fence}"


def receipt_counts(receipts: list[dict[str, Any]]) -> dict[str, int]:
    """Count supplied fields, not unique hashes or inferred command outcomes."""
    return {
        "receipts_total": len(receipts),
        "receipts_with_sha256": sum(bool(schema.SHA256_HEX_RE.fullmatch(r["stdout_sha256"])) for r in receipts),
        "receipts_with_timestamp": sum(bool(r["timestamp"]) for r in receipts),
        "receipts_with_excerpt": sum(bool(r["excerpt"].strip()) for r in receipts),
    }


def receipt_note(counts: dict[str, Any]) -> str:
    total = counts["receipts_total"]
    if not total:
        return "No command receipts recorded in this sample."
    return (
        f"{counts['receipts_with_sha256']}/{total} with stdout SHA-256, "
        f"{counts['receipts_with_timestamp']}/{total} with timestamps, "
        f"{counts['receipts_with_excerpt']}/{total} with excerpts. "
        "Record hashes do not verify command output."
    )


def build_evidence_packet(
    record: dict[str, Any],
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Build a digest-verified evidence packet from a validated outcome record."""
    normalized = schema.validate_and_normalize_outcome(record)
    stamp = (
        schema.normalize_timestamp(generated_at, "generated_at")
        if generated_at is not None
        else schema.utc_now_iso()
    )
    receipts = [
        {
            "index": idx,
            "command": item["command"],
            "exit_code": item["exit_code"],
            "timestamp": item["timestamp"],
            "stdout_sha256": item["stdout_sha256"],
            "excerpt": item["excerpt"],
        }
        for idx, item in enumerate(normalized["command_receipts"])
    ]
    impact = normalized["impact"]
    review = schema.is_pr_review(normalized["trigger_kind"], normalized["run_id"])
    verified = schema.is_verified(normalized["status"], normalized["pr"]["state"], review)
    scope_out: dict[str, Any] = {
        "clusters": list(normalized["scope"]["clusters"]),
        "namespaces": list(normalized["scope"]["namespaces"]),
        "repo": normalized["scope"]["repo"],
    }
    for opt_key in ("cluster_count", "cohort", "clusters_truncated"):
        if opt_key in normalized["scope"]:
            scope_out[opt_key] = normalized["scope"][opt_key]
    meta_out: dict[str, Any] = {
        "run_id": normalized["run_id"],
        "timestamp": normalized["timestamp"],
        "source_schema": normalized["schema"],
        "latency_ms": normalized["latency_ms"],
        "time_to_triage_s": normalized["time_to_triage_s"],
        "token_usage": dict(normalized["token_usage"]),
    }
    if "session_id" in normalized:
        meta_out["session_id"] = normalized["session_id"]
    packet: dict[str, Any] = {
        "schema": schema.EVIDENCE_SCHEMA,
        "generated_at": stamp,
        "metadata": meta_out,
        "capability": {
            "name": normalized["capability"],
            "kind": normalized["capability_kind"],
            "criteria_revision": normalized["criteria_revision"],
        },
        "trigger": {
            "kind": normalized["trigger_kind"],
            "id": normalized["trigger_id"],
        },
        "scope": scope_out,
        "verdict": {
            "status": normalized["status"],
            "summary": normalized["verdict_summary"],
        },
        "command_receipts": receipts,
        "receipt_coverage": receipt_counts(receipts),
        "evidence_refs": list(normalized["evidence_refs"]),
        "pull_request": dict(normalized["pr"]),
        "impact": {
            "modeled": {
                "monthly_usd": impact["modeled_monthly_usd"],
                "note": MODELED_NOTE,
            },
            "verified": {
                "monthly_usd": impact["verified_monthly_usd"],
                "note": VERIFIED_NOTE,
            },
            "findings_count": impact["findings_count"],
            # Keep the submitted value separate from its reporting classification.
            "findings_fixed": impact["findings_fixed"],
            "verified_findings_fixed": impact["findings_fixed"] if verified else 0,
            "findings_cleared_on_review": impact["findings_fixed"] if review else 0,
            "incidents_avoided": impact["incidents_avoided"],
            "unit_notes": impact["unit_notes"],
        },
    }
    if "finding_ids" in normalized:
        packet["finding_ids"] = list(normalized["finding_ids"])
    packet[CONTENT_DIGEST_KEY] = compute_content_sha256(packet)
    packet[PACKET_DIGEST_KEY] = compute_packet_sha256(packet)
    return packet


def verify_packet_reason(packet: Any) -> tuple[bool, str]:
    """Verify ``packet_sha256`` (and ``run_content_sha256`` if present)."""
    if not isinstance(packet, dict):
        return False, "packet must be a JSON object"
    if packet.get("schema") != schema.EVIDENCE_SCHEMA:
        return False, f"unexpected schema: {packet.get('schema')!r}"
    provided = packet.get(PACKET_DIGEST_KEY)
    if not isinstance(provided, str) or not schema.SHA256_HEX_RE.match(provided):
        return False, "packet_sha256 is missing or malformed"
    try:
        expected = compute_packet_sha256(packet)
    except (TypeError, ValueError, RecursionError, OverflowError) as exc:
        return False, f"packet is not JSON-serializable: {exc}"
    if not hmac.compare_digest(expected.encode("ascii"), provided.encode("ascii")):
        return False, "packet_sha256 mismatch"
    if CONTENT_DIGEST_KEY in packet:
        provided_content = packet.get(CONTENT_DIGEST_KEY)
        if not isinstance(provided_content, str) or not schema.SHA256_HEX_RE.match(provided_content):
            return False, "run_content_sha256 is malformed"
        try:
            expected_content = compute_content_sha256(packet)
        except (TypeError, ValueError, RecursionError, OverflowError) as exc:
            return False, f"packet content is not JSON-serializable: {exc}"
        if not hmac.compare_digest(expected_content.encode("ascii"), provided_content.encode("ascii")):
            return False, "run_content_sha256 mismatch"
    return True, "ok"


def verify_packet(packet: Any) -> bool:
    """Return ``True`` iff ``packet`` matches its ``packet_sha256`` digest."""
    ok, _ = verify_packet_reason(packet)
    return ok


def _render_details(summary: str, body: str) -> str:
    try:
        from agentic import formatting  # type: ignore[import-not-found]

        fn = getattr(formatting, "render_details", None)
        if callable(fn):
            return str(fn(summary, body))
    except ImportError:
        pass
    safe_summary = summary.replace("<", "&lt;").replace(">", "&gt;")
    return f"<details>\n<summary>{safe_summary}</summary>\n\n{body.strip()}\n\n</details>"


def _friendly_capability_name(capability: str) -> str:
    try:
        from agentic import formatting  # type: ignore[import-not-found]

        fn = getattr(formatting, "friendly_capability_name", None)
        if callable(fn):
            return str(fn(capability))
    except ImportError:
        pass
    return capability.replace("-", " ").replace("_", " ").strip().title() or capability


def format_evidence_markdown(packet: dict[str, Any]) -> str:
    """Render an evidence packet as a reader-first CAB/audit-ready Markdown report."""
    meta = packet["metadata"]
    cap = packet["capability"]
    trigger = packet["trigger"]
    scope = packet["scope"]
    verdict = packet["verdict"]
    pr = packet["pull_request"]
    impact = packet["impact"]
    usage = meta["token_usage"]
    receipts = packet["command_receipts"]
    friendly_cap = _friendly_capability_name(str(cap["name"]))

    pr_line = "None"
    if pr["url"]:
        pr_label = f"#{pr['number']}" if pr["number"] is not None else pr["url"]
        pr_line = f"[{pr_label}]({pr['url']}) (state: `{pr['state']}`, edited by human: `{str(pr['edited_by_human']).lower()}`)"
    elif pr["state"] and pr["state"] != schema.PR_STATE_NONE:
        pr_line = f"state `{pr['state']}` ({pr['repo'] or 'unspecified repo'})"

    reported = impact["findings_fixed"]
    if schema.is_pr_review(trigger["kind"], meta["run_id"]):
        resolution = f"{reported} cleared on PR review (not deployment verification)"
    else:
        resolution = f"{reported} reported fixed"
    summary_lines = [
        f"# Evidence Packet: {friendly_cap} (`{meta['run_id']}`)",
        "",
        "## Summary",
        "",
        f"{verdict['summary'] or 'No verdict summary recorded.'}",
        "",
        f"- **Status:** `{verdict['status']}`",
        f"- **Findings:** {impact['findings_count']} observed, {resolution}",
        f"- **Receipt coverage:** {receipt_note(receipt_counts(receipts))}",
        f"- **Reported incidents avoided:** {impact['incidents_avoided']}",
        f"- **Modeled monthly savings (estimate):** ${impact['modeled']['monthly_usd']:,.2f}/mo",
        f"- **Verified monthly savings (realized):** ${impact['verified']['monthly_usd']:,.2f}/mo",
        f"- **Pull request:** {pr_line}",
    ]
    if impact["unit_notes"]:
        summary_lines.append(f"- **Impact notes:** {impact['unit_notes']}")
    if packet["evidence_refs"]:
        summary_lines.extend(["", "### Evidence References", ""])
        for ref in packet["evidence_refs"]:
            summary_lines.append(f"- {ref}")

    metadata_lines = [
        f"- Run ID: `{meta['run_id']}`",
        f"- Timestamp: `{meta['timestamp']}`",
        f"- Generated at: `{packet['generated_at']}`",
        f"- Capability: `{cap['name']}` (kind: `{cap['kind'] or 'unspecified'}`)",
        f"- Criteria revision: `{cap['criteria_revision'] or 'none'}`",
        f"- Trigger: `{trigger['kind']}` (id: `{trigger['id'] or 'none'}`)",
        f"- Latency: {meta['latency_ms']} ms",
        f"- Time to triage: {meta['time_to_triage_s'] if meta['time_to_triage_s'] is not None else 'N/A'} s",
        (
            f"- Token usage: {usage['input_tokens']} in / {usage['output_tokens']} out "
            f"(model: `{usage['model'] or 'unspecified'}`, cost: ${usage['cost_usd']:.4f})"
        ),
        f"- PR forge / repo / risk: `{pr['forge'] or 'none'}` / `{pr['repo'] or 'none'}` / `{pr['risk_level'] or 'unspecified'}`",
    ]
    if meta.get("session_id"):
        metadata_lines.insert(1, f"- Session ID: `{meta['session_id']}`")

    scope_lines = [
        f"- Clusters: {', '.join(scope['clusters']) if scope['clusters'] else 'none'}",
        f"- Namespaces: {', '.join(scope['namespaces']) if scope['namespaces'] else 'none'}",
        f"- Repository: `{scope['repo'] or 'none'}`",
    ]
    if "cluster_count" in scope:
        scope_lines.insert(0, f"- Cluster count: {scope['cluster_count']}")
    if scope.get("cohort"):
        scope_lines.append(f"- Cohort: `{scope['cohort']}`")
    if "clusters_truncated" in scope:
        scope_lines.append(
            f"- Clusters truncated: `{str(bool(scope['clusters_truncated'])).lower()}`"
        )

    receipt_lines: list[str] = []
    if not receipts:
        receipt_lines.append("No command receipts recorded.")
    else:
        for receipt in receipts:
            receipt_lines.extend(
                [
                    f"### Receipt {receipt['index']}",
                    "",
                    f"- Command: `{receipt['command']}`",
                    f"- Exit code: `{receipt['exit_code']}`",
                    f"- Timestamp: `{receipt['timestamp'] or 'unspecified'}`",
                    f"- stdout SHA-256: `{receipt['stdout_sha256'] or 'none'}`",
                ]
            )
            if receipt["excerpt"]:
                receipt_lines.extend(["", markdown_code_fence(receipt["excerpt"], "text")])
            receipt_lines.append("")

    integrity_lines = [f"- `{PACKET_DIGEST_KEY}`: `{packet[PACKET_DIGEST_KEY]}`"]
    if packet.get(CONTENT_DIGEST_KEY):
        integrity_lines.append(f"- `{CONTENT_DIGEST_KEY}`: `{packet[CONTENT_DIGEST_KEY]}`")

    sections = [
        "\n".join(summary_lines),
        _render_details("Metadata", "\n".join(metadata_lines)),
        _render_details("Scope", "\n".join(scope_lines)),
        _render_details(f"Command Receipts ({len(receipts)})", "\n".join(receipt_lines)),
        _render_details("Integrity", "\n".join(integrity_lines)),
    ]
    return "\n\n".join(sections)
