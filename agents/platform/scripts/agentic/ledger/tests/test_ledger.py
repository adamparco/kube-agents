"""Offline unit and integration tests for ``agentic.ledger`` (Primitive P5)."""

from __future__ import annotations

import csv
import http.client
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parents[3]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agentic.ledger import (  # noqa: E402
    CHAT_SCHEMA,
    EVIDENCE_SCHEMA,
    LEDGER_AUTH_TOKEN_ENV,
    OUTCOME_SCHEMA,
    REFINEMENT_SCHEMA,
    VALUE_SUMMARY_SCHEMA,
    OutcomeStore,
    ValidationError,
    build_evidence_packet,
    create_server,
    default_host_monthly_usd,
    detect_refinements,
    format_card,
    format_csv,
    format_markdown,
    import_legacy_directory,
    main,
    migrate_legacy_ledger,
    resolve_ledger_db_path,
    schema,
    summarize_outcomes,
    validate_and_normalize_outcome,
    verify_packet,
    verify_packet_reason,
)
from agentic.ledger.evidence import format_evidence_markdown  # noqa: E402
from agentic.ledger.refinement import format_refinements_markdown  # noqa: E402

FIXED_NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
SEVERITY_TOKEN_RE = re.compile(r"^[a-z0-9-]{1,16}$")


def make_outcome(
    run_id: str,
    *,
    timestamp: str | None = None,
    capability: str = "cve-advisory-triage",
    capability_kind: str = "advisory",
    trigger_kind: str = "schedule",
    status: str = "clean",
    pr_state: str = "none",
    pr_number: int = 42,
    edited_by_human: bool = False,
    modeled: float = 0.0,
    verified: float = 0.0,
    findings_count: int = 0,
    findings_fixed: int = 0,
    incidents_avoided: int = 0,
    cost_usd: float = 0.0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    time_to_triage_s: float | None = None,
    finding_ids: list[str] | None = None,
    evidence_refs: list[str] | None = None,
    receipts: list[dict] | None = None,
    verdict_summary: str = "ok",
) -> dict:
    payload: dict = {
        "schema": OUTCOME_SCHEMA,
        "run_id": run_id,
        "timestamp": timestamp or FIXED_NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "capability": capability,
        "capability_kind": capability_kind,
        "criteria_revision": "abc123def4567890",
        "trigger_kind": trigger_kind,
        "trigger_id": f"trig-{run_id}",
        "scope": {"clusters": ["prod-us"], "namespaces": ["payments"], "repo": "acme/gitops"},
        "status": status,
        "command_receipts": receipts or [],
        "evidence_refs": evidence_refs or [],
        "token_usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "model": "gemini-test",
            "cost_usd": cost_usd,
        },
        "latency_ms": 250,
        "time_to_triage_s": time_to_triage_s,
        "pr": {
            "forge": "github" if pr_state != "none" else "",
            "repo": "acme/gitops" if pr_state != "none" else "",
            "number": pr_number if pr_state != "none" else None,
            "url": f"https://github.com/acme/gitops/pull/{pr_number}" if pr_state != "none" else "",
            "state": pr_state,
            "edited_by_human": edited_by_human,
            "risk_level": "low" if pr_state != "none" else "",
        },
        "impact": {
            "modeled_monthly_usd": modeled,
            "verified_monthly_usd": verified,
            "findings_count": findings_count,
            "findings_fixed": findings_fixed,
            "incidents_avoided": incidents_avoided,
            "unit_notes": "unit test",
        },
        "verdict_summary": verdict_summary,
    }
    if finding_ids is not None:
        payload["finding_ids"] = finding_ids
    return payload


class SchemaValidationTests(unittest.TestCase):
    def test_valid_outcome_normalizes_timestamp_to_utc_z(self) -> None:
        rec = make_outcome("run-tz", timestamp="2026-12-19T14:30:00+02:00")
        norm = validate_and_normalize_outcome(rec)
        self.assertEqual(norm["timestamp"], "2026-12-19T12:30:00Z")
        self.assertEqual(norm["schema"], OUTCOME_SCHEMA)

    def test_rejects_invalid_schema_status_trigger_and_pr_state(self) -> None:
        for mut in (
            lambda r: r.__setitem__("schema", "other/v1"),
            lambda r: r.__setitem__("status", "unknown-status"),
            lambda r: r.__setitem__("trigger_kind", "webhook"),
            lambda r: r["pr"].__setitem__("state", "draft"),
            lambda r: r.__setitem__("run_id", "../escape"),
            lambda r: r.__setitem__("run_id", "a/b"),
            lambda r: r.__setitem__("run_id", "   "),
            lambda r: r.__setitem__("timestamp", "not-a-date"),
        ):
            rec = make_outcome("run-bad")
            mut(rec)
            with self.assertRaises(ValidationError):
                validate_and_normalize_outcome(rec)

    def test_rejects_negative_and_non_finite_numbers(self) -> None:
        for mut in (
            lambda r: r["token_usage"].__setitem__("input_tokens", -1),
            lambda r: r["token_usage"].__setitem__("output_tokens", -5),
            lambda r: r["token_usage"].__setitem__("input_tokens", True),
            lambda r: r["token_usage"].__setitem__("cost_usd", -0.01),
            lambda r: r["token_usage"].__setitem__("cost_usd", float("nan")),
            lambda r: r["impact"].__setitem__("modeled_monthly_usd", -10.0),
            lambda r: r["impact"].__setitem__("verified_monthly_usd", float("inf")),
            lambda r: r["impact"].__setitem__("findings_count", -1),
            lambda r: r["impact"].__setitem__("findings_fixed", -1),
            lambda r: r["impact"].__setitem__("incidents_avoided", -1),
            lambda r: r.__setitem__("latency_ms", -10),
            lambda r: r.__setitem__("time_to_triage_s", -0.5),
        ):
            rec = make_outcome("run-neg")
            mut(rec)
            with self.assertRaises(ValidationError):
                validate_and_normalize_outcome(rec)

    def test_rejects_merged_impact_keys(self) -> None:
        for key in schema.FORBIDDEN_MERGED_IMPACT_KEYS:
            rec = make_outcome("run-merged")
            rec["impact"][key] = 100.0
            with self.assertRaises(ValidationError):
                validate_and_normalize_outcome(rec)


class StoreAndIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "ledger.db"
        self.jsonl_path = Path(self.tmp.name) / "ledger.jsonl"
        self.store = OutcomeStore(self.db_path)
        self.addCleanup(self.store.close)

    def test_wal_mode_enabled(self) -> None:
        self.assertEqual(self.store.journal_mode(), "wal")

    def test_explain_query_plan_uses_indexes_no_full_scan(self) -> None:
        for idx in range(150):
            ts = (FIXED_NOW - timedelta(hours=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.store.record(
                make_outcome(
                    f"run-{idx:03d}",
                    timestamp=ts,
                    capability=f"cap-{idx % 5}",
                    status="findings" if idx % 3 == 0 else "verified",
                    pr_state="merged" if idx % 2 == 0 else "open",
                    findings_count=1,
                    finding_ids=[f"f-{idx % 4}"] if idx % 3 == 0 else None,
                )
            )
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("ANALYZE")
            conn.commit()
        plans = self.store.explain_core_queries()
        self.assertGreaterEqual(len(plans), 14)
        for name, details in plans.items():
            joined = " | ".join(details)
            self.assertNotIn("SCAN ", joined, f"query {name} performed table scan: {joined}")
            self.assertTrue(
                any("SEARCH " in line and "INDEX" in line for line in details),
                f"query {name} did not use an index: {joined}",
            )

    def test_idempotent_upsert_lifecycle_and_jsonl_mirror(self) -> None:
        proposed = make_outcome(
            "run-life",
            status="proposed",
            pr_state="open",
            modeled=500.0,
            verified=0.0,
            findings_count=1,
            finding_ids=["no-pdb.prod.pay.web"],
        )
        res1 = self.store.record(proposed, jsonl_path=self.jsonl_path)
        self.assertEqual(res1["action"], "inserted")

        # Exact replay is unchanged and does not append a duplicate line.
        res_dup = self.store.record(proposed, jsonl_path=self.jsonl_path)
        self.assertEqual(res_dup["action"], "unchanged")

        # Transition proposed -> verified (omitting modeled preserves 500.0).
        verified_update = make_outcome("run-life", status="verified", pr_state="merged")
        verified_update["impact"] = {"verified_monthly_usd": 420.0, "findings_fixed": 1}
        res2 = self.store.record(verified_update, jsonl_path=self.jsonl_path)
        self.assertEqual(res2["action"], "updated")
        stored = self.store.get_run("run-life")
        assert stored is not None
        self.assertEqual(stored["impact"]["modeled_monthly_usd"], 500.0)
        self.assertEqual(stored["impact"]["verified_monthly_usd"], 420.0)
        self.assertEqual(stored["pr"]["state"], "merged")

        # Unresolved findings index cleared once verified.
        unresolved = self.store.query_unresolved_findings(
            "2026-01-01T00:00:00Z", "2026-12-31T23:59:59Z"
        )
        self.assertEqual(unresolved, {})

        # Transition verified -> reverted zeros verified impact without duplicating row.
        reverted_update = make_outcome(
            "run-life", status="reverted", pr_state="merged", modeled=500.0, verified=0.0
        )
        res3 = self.store.record(reverted_update, jsonl_path=self.jsonl_path)
        self.assertEqual(res3["action"], "updated")
        rows = self.store.query_by_capability("cve-advisory-triage")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "reverted")

        # JSONL mirror kept append-only history of the 3 distinct revisions.
        lines = self.jsonl_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(
            [json.loads(line)["status"] for line in lines],
            ["proposed", "verified", "reverted"],
        )

    def test_covering_filter_helpers(self) -> None:
        self.store.record(make_outcome("r1", capability="a", status="verified", pr_state="merged"))
        self.store.record(make_outcome("r2", capability="b", status="error", pr_state="closed"))
        self.assertEqual([r["run_id"] for r in self.store.query_by_capability("a")], ["r1"])
        self.assertEqual([r["run_id"] for r in self.store.query_by_status("error")], ["r2"])
        self.assertEqual([r["run_id"] for r in self.store.query_by_pr_state("closed")], ["r2"])

    def test_connect_pragmas_and_optional_schema_fields(self) -> None:
        conn = self.store._get_conn()
        self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)  # NORMAL
        self.assertEqual(conn.execute("PRAGMA temp_store").fetchone()[0], 2)  # MEMORY
        self.assertEqual(conn.execute("PRAGMA journal_size_limit").fetchone()[0], 134217728)

        rec = make_outcome("rollup-5k")
        rec["session_id"] = "sess-123"
        rec["scope"] = {
            "clusters": ["c-1", "c-2"],
            "namespaces": [],
            "repo": "acme/gitops",
            "cluster_count": 5000,
            "cohort": "prod-us",
            "clusters_truncated": True,
        }
        res = self.store.record(rec)
        self.assertEqual(res["action"], "inserted")
        stored = self.store.get_run("rollup-5k")
        assert stored is not None
        self.assertEqual(stored["session_id"], "sess-123")
        self.assertEqual(stored["scope"]["cluster_count"], 5000)
        self.assertEqual(stored["scope"]["cohort"], "prod-us")
        self.assertTrue(stored["scope"]["clusters_truncated"])

        # Lifecycle update preserves session_id and optional scope fields.
        upd = make_outcome("rollup-5k", status="verified", pr_state="merged")
        upd.pop("scope")
        self.store.record(upd)
        stored2 = self.store.get_run("rollup-5k")
        assert stored2 is not None
        self.assertEqual(stored2["session_id"], "sess-123")
        self.assertEqual(stored2["scope"]["cluster_count"], 5000)

        # Invalid optional fields rejected.
        bad = make_outcome("rollup-bad")
        bad["scope"]["cluster_count"] = -1
        with self.assertRaises(ValidationError):
            validate_and_normalize_outcome(bad)
        bad2 = make_outcome("rollup-bad2")
        bad2["scope"]["clusters_truncated"] = "yes"
        with self.assertRaises(ValidationError):
            validate_and_normalize_outcome(bad2)

    def test_daily_rollups_upsert_deltas_backfill_and_pruning(self) -> None:
        old_ts = (FIXED_NOW - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
        mid_ts = (FIXED_NOW - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
        new_ts = (FIXED_NOW - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

        self.store.record(
            make_outcome(
                "old-run",
                timestamp=old_ts,
                capability="cap-a",
                status="proposed",
                pr_state="open",
                modeled=200.0,
                findings_count=2,
                finding_ids=["f-old"],
                cost_usd=1.25,
                input_tokens=100,
                output_tokens=50,
            )
        )
        # Update same run_id across status/pr_state to verify delta subtraction and cleanup.
        self.store.record(
            make_outcome(
                "old-run",
                timestamp=old_ts,
                capability="cap-a",
                status="verified",
                pr_state="merged",
                modeled=200.0,
                verified=150.0,
                findings_count=2,
                findings_fixed=2,
                cost_usd=2.50,
            )
        )
        self.store.record(
            make_outcome(
                "mid-run",
                timestamp=mid_ts,
                capability="cap-b",
                status="findings",
                findings_count=1,
                finding_ids=["f-mid"],
            )
        )
        self.store.record(
            make_outcome(
                "new-run",
                timestamp=new_ts,
                capability="cap-a",
                trigger_kind="pr",
                status="blocked",
                pr_state="open",
            )
        )
        self.store.record(
            make_outcome(
                "legacy-postmerge-keep",
                pr_number=43,
                timestamp=new_ts,
                capability="cap-a",
                trigger_kind="pr",
                status="verified",
                pr_state="merged",
            )
        )

        # Simulate upgrade from a DB without outcome_daily_rollups and verify backfill.
        self.store.close()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("DELETE FROM outcome_daily_rollups")
            conn.commit()
        self.store = OutcomeStore(self.db_path)
        self.addCleanup(self.store.close)

        # Window > 90d reads rollups cleanly and preserves BUG-028.
        long_summary = summarize_outcomes(self.store, days=180, host_monthly_usd=0.0, now=FIXED_NOW)
        self.assertEqual(long_summary["totals"]["runs_total"], 4)
        self.assertEqual(long_summary["totals"]["verified_monthly_usd"], 150.0)
        self.assertEqual(long_summary["totals"]["llm_cost_usd"], 2.5)
        self.assertEqual(long_summary["totals"]["prs_opened"], 2)
        self.assertEqual(long_summary["totals"]["prs_merged_unedited"], 2)

        # Prune raw runs > 90d and findings > 30d using small batch size; rollups stay intact.
        stats = self.store.prune_old_runs(
            retention_days=90,
            findings_retention_days=30,
            batch_size=1,
            now_iso=FIXED_NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        self.assertEqual(stats["runs_deleted"], 1)
        self.assertEqual(stats["findings_deleted"], 1)
        self.assertIsNone(self.store.get_run("old-run"))
        self.assertIsNotNone(self.store.get_run("mid-run"))

        # Rollup-backed summary still includes pruned run.
        after_prune = summarize_outcomes(self.store, days=180, host_monthly_usd=0.0, now=FIXED_NOW)
        self.assertEqual(after_prune["totals"]["runs_total"], 4)
        self.assertEqual(after_prune["totals"]["verified_monthly_usd"], 150.0)

        # Checkpoint PASSIVE succeeds and invalid mode is rejected.
        ckpt = self.store.checkpoint("PASSIVE")
        self.assertEqual(ckpt["mode"], "PASSIVE")
        with self.assertRaises(ValidationError):
            self.store.checkpoint("INVALID")

        # Partial-day prune inside <= 90d falls back to rollups without losing pruned count.
        stats_short = self.store.prune_old_runs(
            retention_days=10,
            findings_retention_days=10,
            batch_size=10,
            now_iso=FIXED_NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        self.assertEqual(stats_short["runs_deleted"], 1)
        short_after = summarize_outcomes(self.store, days=60, host_monthly_usd=0.0, now=FIXED_NOW)
        self.assertEqual(short_after["totals"]["runs_total"], 3)

    def test_lazy_prune_runs_at_most_once_per_hour(self) -> None:
        old_ts = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
        now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.store.record(make_outcome("ancient-1", timestamp=old_ts))
        with mock.patch.object(self.store, "prune_old_runs", wraps=self.store.prune_old_runs) as spy:
            self.store.record(make_outcome("fresh-1", timestamp=now_ts))
            self.assertEqual(spy.call_count, 0)
            self.store._last_prune_monotonic -= 3601.0
            self.store.record(make_outcome("fresh-2", timestamp=now_ts))
            self.assertEqual(spy.call_count, 1)
            self.assertIsNone(self.store.get_run("ancient-1"))
            self.store.record(make_outcome("fresh-3", timestamp=now_ts))
            self.assertEqual(spy.call_count, 1)

    def test_query_repeated_findings_sql_caps_samples_and_triage_percentiles(self) -> None:
        for idx in range(25):
            ts = (FIXED_NOW - timedelta(hours=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.store.record(
                make_outcome(
                    f"rep-{idx:02d}",
                    timestamp=ts,
                    capability="noisy-cap",
                    status="findings",
                    findings_count=1,
                    finding_ids=["same.key"],
                    time_to_triage_s=float(idx + 1),
                )
            )
        start = (FIXED_NOW - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        end = FIXED_NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
        repeated = self.store.query_repeated_findings_sql(
            start, end, min_occurrences=3, limit_per_capability=10, max_sample_run_ids=10
        )
        self.assertEqual(repeated["noisy-cap"][0]["occurrences"], 25)
        self.assertEqual(len(repeated["noisy-cap"][0]["run_ids"]), 10)

        summary = summarize_outcomes(self.store, days=5, now=FIXED_NOW)
        # Odd count 1..25: median = 13.0, p95 nearest rank ceil(0.95*25)=24 -> 24.0.
        self.assertEqual(summary["totals"]["median_time_to_triage_s"], 13.0)
        self.assertEqual(summary["totals"]["p95_time_to_triage_s"], 24.0)

        # Refinement caps days to MAX_RAW_WINDOW_DAYS (90) and bounds run_ids to 10.
        report = detect_refinements(self.store, days=3650, min_runs=5, now=FIXED_NOW)
        self.assertEqual(report["window_days"], 90)
        self.assertEqual(len(report["proposals"][0]["repeated_findings"][0]["run_ids"]), 10)


class LegacyImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = OutcomeStore(self.root / "ledger.db")
        self.addCleanup(self.store.close)
        self.src = self.root / "legacy"
        self.src.mkdir()

    def test_import_audit_and_post_merge_idempotent_and_corrupt_safe(self) -> None:
        audit_dir = self.src / "pdb-audit" / "acme" / "gitops" / "runs"
        audit_dir.mkdir(parents=True)
        audit_env = {
            "audit_id": "pdb-audit",
            "repo": "acme/gitops",
            "finished_at": "2026-12-18T08:00:00Z",
            "status": "FINDINGS",
            "scheduled": True,
            "current_ids": ["no-pdb.c1.ns.a", "no-pdb.c1.ns.b"],
            "resolved_ids": ["no-pdb.c1.ns.old"],
            "issue_url": "https://github.com/acme/gitops/issues/7",
            "inspect_s": 12.5,
            "publish_s": 1.5,
        }
        (audit_dir / "20261218T080000Z.json").write_text(json.dumps(audit_env), encoding="utf-8")
        # latest.json copy should deduplicate cleanly via deterministic run_id.
        (audit_dir.parent / "latest.json").write_text(json.dumps(audit_env), encoding="utf-8")
        # Sidecar and internal _state dir should be ignored, not corrupt.
        (audit_dir / "20261218T080000Z.writer").write_text("shell", encoding="utf-8")
        state_dir = self.src / "_state" / "pdb-audit"
        state_dir.mkdir(parents=True)
        (state_dir / "r1.json").write_text('{"run_id":"r1"}', encoding="utf-8")

        # Post-merge JSONL with 2 valid rows and 1 corrupt line.
        pm_lines = [
            json.dumps(
                {
                    "url": "https://github.com/acme/gitops/pull/101",
                    "repo": "acme/gitops",
                    "number": 101,
                    "kind": "no-pdb",
                    "finding_id": "no-pdb.c1.ns.old",
                    "cluster": "c1",
                    "namespace": "ns",
                    "merged_at": "2026-12-18T09:00:00Z",
                    "outcome": "verified_fixed",
                    "outcome_at": "2026-12-18T10:00:00Z",
                    "human_edited": 0,
                    "risk_level": "low",
                }
            ),
            "{not-valid-json",
            json.dumps(
                {
                    "url": "https://github.com/acme/gitops/pull/102",
                    "repo": "acme/gitops",
                    "number": 102,
                    "kind": "no-pdb",
                    "closed_at": "2026-12-18T11:00:00Z",
                }
            ),
        ]
        (self.src / "post_merge.jsonl").write_text("\n".join(pm_lines) + "\n", encoding="utf-8")
        (self.src / "broken.json").write_text("{truncated", encoding="utf-8")
        (self.src / "unrelated.json").write_text('{"hello": "world"}', encoding="utf-8")

        first = import_legacy_directory(self.store, self.src)
        self.assertEqual(first["records_inserted"], 3)
        self.assertEqual(first["records_unchanged"], 1)  # latest.json duplicate
        self.assertEqual(first["files_corrupt"], 1)
        self.assertEqual(first["records_corrupt"], 1)
        self.assertEqual(first["records_skipped"], 1)
        self.assertEqual(first["files_ignored"], 2)

        second = import_legacy_directory(self.store, self.src)
        self.assertEqual(second["records_inserted"], 0)
        self.assertEqual(second["records_updated"], 0)
        self.assertEqual(second["records_unchanged"], 4)


class AggregatorEvidenceRefinementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = OutcomeStore(Path(self.tmp.name) / "ledger.db")
        self.addCleanup(self.store.close)

    def test_report_repeated_pr_and_linked_proposals(self) -> None:
        self.store.record(make_outcome("first", capability="backup", status="proposed", pr_state="open"))
        self.store.record(make_outcome("repeat", capability="backup", status="findings", pr_state="open"))
        self.store.record(make_outcome(
            "two-proposals", capability="policy", status="proposed", pr_state="open", pr_number=43,
            evidence_refs=[
                "https://github.com/acme/gitops/pull/43",
                "https://github.com/acme/gitops/pull/44",
                "https://github.com/acme/gitops/pull/44",
                "https://github.com/acme/gitops/issues/45",
                "https://github.com/acme/other/pull/46",
            ],
        ))
        # Rebuild the index as on upgrade from a pre-projection database.
        self.store.close()
        with closing(sqlite3.connect(self.store.db_path)) as conn:
            conn.execute("DROP TABLE IF EXISTS outcome_proposal_refs")
            conn.execute("DELETE FROM migration_meta WHERE key LIKE 'run_refs_backfilled_%'")
            conn.commit()
        self.store = OutcomeStore(self.store.db_path)
        self.addCleanup(self.store.close)
        summary = summarize_outcomes(self.store, now=FIXED_NOW)
        self.assertEqual(summary["by_capability"]["backup"]["prs_opened"], 1)
        self.assertEqual(summary["by_capability"]["policy"]["prs_opened"], 2)
        self.assertEqual(summary["totals"]["prs_opened"], 3)
        self.assertEqual(summary["totals"]["prs_state_unknown"], 1)
        self.assertIsNone(summary["totals"]["pr_merge_rate"])
        self.assertIn("1 linked PR", format_markdown(summary))
        self.store.sync_pr_outcome("acme/gitops", 42, "merged", edited_by_human=True)
        self.store.record(make_outcome("confirmation", capability="policy", status="verified",
                                       pr_state="merged", pr_number=44))
        for days in (7, 180):
            totals = summarize_outcomes(self.store, days=days, now=FIXED_NOW)["totals"]
            self.assertEqual(totals["prs_opened"], 3)
            self.assertEqual(totals["prs_merged_edited"], 1)
            self.assertEqual(totals["prs_state_unknown"], 0)
            self.assertAlmostEqual(totals["pr_merge_rate"], 2 / 3, places=4)

    def test_report_pr_identity_is_global_but_not_inferred_from_unrelated_links(self) -> None:
        refs = ["https://github.com/acme/gitops/pull/42", "https://github.com/acme/gitops/pull/43"]
        self.store.record(make_outcome("audit", capability="alpha", status="findings",
                                       pr_state="open", evidence_refs=refs))
        self.store.record(make_outcome("other", capability="beta", status="proposed", pr_state="open"))
        self.store.record(make_outcome("review", capability="beta", trigger_kind="pr",
                                       status="clean", pr_state="open", evidence_refs=refs))
        report = summarize_outcomes(self.store, now=FIXED_NOW)
        self.assertEqual(report["totals"]["prs_opened"], 1)
        self.assertEqual(report["by_capability"]["alpha"]["prs_opened"], 1)
        self.assertEqual(report["by_capability"]["beta"]["prs_opened"], 1)
        missing = make_outcome("missing", capability="alpha", status="proposed", pr_state="open")
        missing["pr"]["number"] = None
        self.store.record(missing)
        totals = summarize_outcomes(self.store, now=FIXED_NOW)["totals"]
        self.assertEqual(totals["pr_runs_unidentified"], 1)
        self.assertIsNone(totals["pr_merge_rate"])

    def test_report_older_terminal_pr_is_not_reopened_by_a_stale_repeat(self) -> None:
        self.store.record(make_outcome("merged", status="verified", pr_state="merged",
                                       timestamp="2026-12-18T10:00:00Z"))
        self.store.record(make_outcome("repeat", status="findings", pr_state="open"))
        totals = summarize_outcomes(self.store, now=FIXED_NOW)["totals"]
        self.assertEqual(totals["prs_opened"], 1)
        self.assertEqual(totals["prs_merged_unedited"], 1)

    def test_report_multi_pr_survives_pruning_and_sync(self) -> None:
        old = (FIXED_NOW - timedelta(days=100)).strftime(schema.UTC_ISO_FORMAT)
        self.store.record(make_outcome(
            "old", timestamp=old, status="proposed", pr_state="open",
            evidence_refs=["https://github.com/acme/gitops/pull/42", "https://github.com/acme/gitops/pull/43"],
        ))
        self.store.prune_old_runs(retention_days=90, now_iso=FIXED_NOW.strftime(schema.UTC_ISO_FORMAT))
        self.assertIsNone(self.store.get_run("old"))
        self.store.sync_pr_outcome("acme/gitops", 42, "closed")
        totals = summarize_outcomes(self.store, days=180, now=FIXED_NOW)["totals"]
        self.assertEqual(totals["prs_opened"], 2)
        self.assertEqual(totals["prs_closed"], 1)
        self.assertEqual(totals["prs_state_unknown"], 1)
        target = Path(self.tmp.name) / "target.db"
        with closing(OutcomeStore(target)) as migrated:
            migrate_legacy_ledger(self.store.db_path, target, migrated)
            moved = summarize_outcomes(migrated, days=180, now=FIXED_NOW)["totals"]
            self.assertEqual(moved["prs_opened"], 2)

    def test_report_missing_pr_state_does_not_trigger_a_close_rate_recommendation(self) -> None:
        self.store.record(make_outcome(
            "proposal", status="proposed", pr_state="closed",
            evidence_refs=["https://github.com/acme/gitops/pull/42", "https://github.com/acme/gitops/pull/43"],
        ))
        refinements = detect_refinements(self.store, min_runs=1, max_close_rate=0.2, now=FIXED_NOW)
        self.assertEqual(len(refinements["proposals"]), 0)

    def test_report_gate_recheck_is_not_a_verified_fix(self) -> None:
        self.store.record(make_outcome("fail", trigger_kind="pr", status="findings", findings_count=4))
        check = make_outcome("recheck", trigger_kind="pr", status="clean", findings_fixed=4)
        self.store.record(check)
        self.store.record(make_outcome("verified", status="verified", pr_state="merged",
                                       findings_count=1, findings_fixed=1))
        for days in (7, 180):
            report = summarize_outcomes(self.store, days=days, now=FIXED_NOW)
            self.assertEqual(report["totals"]["findings_fixed"], 1)
            self.assertEqual(report["totals"]["findings_cleared_on_review"], 4)
            self.assertIn("Cleared on PR review | 4", format_markdown(report))
            row = list(csv.DictReader(io.StringIO(format_csv(report))))[-1]
            self.assertEqual(row["findings_cleared_on_review"], "4")
        packet = build_evidence_packet(check)
        self.assertIn("4 cleared on PR review", format_evidence_markdown(packet))
        self.assertEqual(packet["impact"].get("findings_cleared_on_review"), 4)
        self.assertEqual(packet["impact"].get("verified_findings_fixed"), 0)

    def test_report_filter_preserves_host_share_and_roi(self) -> None:
        self.store.record(make_outcome("one", capability="a", status="verified", verified=60, cost_usd=10))
        self.store.record(make_outcome("two", capability="b"))
        self.store.record(make_outcome("three", capability="b"))
        for days in (30, 180):
            opts = dict(days=days, now=FIXED_NOW, host_monthly_usd=60)
            unfiltered = summarize_outcomes(self.store, **opts)
            filtered = summarize_outcomes(self.store, pack="a", **opts)
            expected = unfiltered["by_capability"]["a"]
            self.assertEqual(filtered["totals"]["estimated_host_cost_usd"], 20 * days / 30)
            self.assertEqual(filtered["totals"]["verified_roi_ratio"], expected["verified_roi_ratio"])
            self.assertEqual(filtered["by_capability"]["a"], expected)
            empty = summarize_outcomes(self.store, pack="missing", **opts)
            self.assertEqual(empty["totals"]["estimated_host_cost_usd"], 0)

    def test_report_receipt_gaps_are_explicit(self) -> None:
        record = make_outcome("partial", receipts=[
            {"command": "first", "exit_code": 0},
            {"command": "second", "stdout_sha256": "123456789abc"},
            {"command": "third", "stdout_sha256": "a" * 64,
             "timestamp": "2026-12-19T12:00:00Z", "excerpt": "done"},
        ])
        self.store.record(record)
        summary = summarize_outcomes(self.store, now=FIXED_NOW)
        self.assertEqual(summary["totals"]["receipt_sha256s"], ["a" * 64])
        self.assertIn("1/3 with stdout SHA-256", format_markdown(summary))
        packet = build_evidence_packet(record)
        self.assertIn("1/3 with stdout SHA-256", format_evidence_markdown(packet))
        self.assertEqual(packet.get("receipt_coverage"), {
            "receipts_total": 3, "receipts_with_sha256": 1,
            "receipts_with_timestamp": 1, "receipts_with_excerpt": 1,
        })
        row = list(csv.DictReader(io.StringIO(format_csv(summary))))[-1]
        self.assertEqual(row["receipts_with_sha256"], "1")
        self.assertEqual(row["receipts_total"], "3")
        for idx in range(12):
            self.store.record(make_outcome(f"r{idx}", receipts=[{"command": "test"}]))
        limited = summarize_outcomes(self.store, now=FIXED_NOW)
        self.assertIn("10/13 runs sampled", format_markdown(limited))
        self.assertTrue(limited["evidence"]["truncated"])

    def test_summary_metrics_roi_and_formatters(self) -> None:
        # Outside 15-day window (should be ignored).
        self.store.record(
            make_outcome(
                "old-1",
                timestamp=(FIXED_NOW - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                status="verified",
                verified=999.0,
            )
        )
        self.store.record(
            make_outcome(
                "r-1",
                capability="rightsize",
                status="verified",
                pr_state="merged",
                edited_by_human=False,
                modeled=1000.0,
                verified=600.0,
                findings_count=4,
                findings_fixed=3,
                incidents_avoided=1,
                cost_usd=10.0,
            )
        )
        self.store.record(
            make_outcome(
                "r-2",
                pr_number=43,
                capability="rightsize",
                status="reverted",
                pr_state="merged",
                edited_by_human=True,
                modeled=300.0,
                verified=250.0,  # Must be excluded because status is reverted.
                cost_usd=5.0,
            )
        )
        self.store.record(
            make_outcome(
                "r-3",
                pr_number=44,
                capability="triage",
                capability_kind="responder",
                trigger_kind="event",
                status="findings",
                pr_state="closed",
                time_to_triage_s=12.0,
                cost_usd=5.0,
            )
        )
        self.store.record(
            make_outcome(
                "r-4",
                pr_number=45,
                capability="triage",
                capability_kind="responder",
                trigger_kind="event",
                status="clean",
                pr_state="open",
                time_to_triage_s=48.0,
                cost_usd=0.0,
            )
        )

        # 15-day window with $100/mo host -> $50 prorated host cost + $20 LLM = $70 total.
        # Verified = $600/mo (reverted excluded) -> window-aligned $300 -> ROI = 300 / 70.
        summary = summarize_outcomes(self.store, days=15, host_monthly_usd=100.0, now=FIXED_NOW)
        self.assertEqual(summary["schema"], VALUE_SUMMARY_SCHEMA)
        totals = summary["totals"]
        self.assertEqual(totals["runs_total"], 4)
        self.assertEqual(totals["modeled_monthly_usd"], 1300.0)
        self.assertEqual(totals["verified_monthly_usd"], 600.0)
        self.assertEqual(totals["llm_cost_usd"], 20.0)
        self.assertEqual(totals["estimated_host_cost_usd"], 50.0)
        self.assertEqual(totals["total_agent_cost_usd"], 70.0)
        self.assertAlmostEqual(totals["verified_roi_ratio"], 300.0 / 70.0, places=4)
        self.assertEqual(totals["prs_opened"], 4)
        self.assertEqual(totals["prs_merged_unedited"], 1)
        self.assertEqual(totals["prs_merged_edited"], 1)
        self.assertEqual(totals["prs_closed"], 1)
        self.assertAlmostEqual(totals["pr_merge_rate"], 0.5)
        self.assertAlmostEqual(totals["pr_unedited_rate"], 0.5)
        self.assertEqual(totals["incidents_triaged"], 2)
        self.assertEqual(totals["incidents_avoided"], 1)
        self.assertEqual(totals["median_time_to_triage_s"], 30.0)
        self.assertEqual(totals["p95_time_to_triage_s"], 48.0)
        self.assertEqual(totals["runs_with_cost"], 3)
        self.assertAlmostEqual(totals["cost_attribution_coverage"], 0.75)
        self.assertEqual(totals["llm_cost_source"], "partial")

        md = format_markdown(summary)
        self.assertIn("Modeled monthly savings", md)
        self.assertIn("Verified monthly savings", md)
        self.assertNotIn("\u2014", md)
        # Plain-English takeaway appears before Executive Totals.
        self.assertLess(md.index("Over the last 15 days"), md.index("## Executive Totals"))
        # Host $ and Total Cost $ formatted to 2 decimals in Markdown (not 4).
        self.assertIn("$50.00", md)
        self.assertNotIn("$50.0000", md)
        self.assertIn("$70.00", md)
        self.assertNotIn("$70.0000", md)

        # Unattributed runs note and 2-decimal prorated host cost in Markdown vs 4 in CSV.
        empty_store = OutcomeStore(Path(self.tmp.name) / "empty.db")
        self.addCleanup(empty_store.close)
        unattr_summary = summarize_outcomes(empty_store, days=30, now=FIXED_NOW)
        self.assertEqual(unattr_summary["totals"]["llm_cost_source"], "none")
        self.assertIsNone(unattr_summary["totals"]["cost_attribution_coverage"])
        zero_cost_store = OutcomeStore(Path(self.tmp.name) / "zero_cost.db")
        self.addCleanup(zero_cost_store.close)
        for i in range(3):
            zero_cost_store.record(make_outcome(f"zc-{i}", capability=f"c-{i % 2}", cost_usd=0.0))
        zc_summary = summarize_outcomes(zero_cost_store, days=30, host_monthly_usd=10.0, now=FIXED_NOW)
        self.assertEqual(zc_summary["totals"]["runs_with_cost"], 0)
        self.assertEqual(zc_summary["totals"]["llm_cost_source"], "unattributed")
        zc_md = format_markdown(zc_summary)
        self.assertIn("(token costs not recorded on runs)", zc_md)
        self.assertIn("$3.33", zc_md)
        self.assertNotIn("$3.3333", zc_md)
        zc_csv = format_csv(zc_summary)
        self.assertIn("3.3333", zc_csv)

        rows = list(csv.DictReader(io.StringIO(format_csv(summary))))
        self.assertEqual(rows[-1]["capability"], "TOTAL")
        self.assertEqual(float(rows[-1]["modeled_monthly_usd"]), 1300.0)
        self.assertEqual(float(rows[-1]["verified_monthly_usd"]), 600.0)

    def test_incoming_pr_review_does_not_inflate_prs_opened(self) -> None:
        self.store.record(
            make_outcome(
                "review-1",
                capability="iac-pr-risk-gate",
                trigger_kind="pr",
                status="blocked",
                pr_state="open",
            )
        )
        self.store.record(
            make_outcome(
                "review-2",
                capability="iac-pr-risk-gate",
                trigger_kind="pr",
                status="clean",
                pr_state="closed",
            )
        )
        self.store.record(
            make_outcome(
                "legacy-postmerge-abc123",
                capability="blocking-pdb",
                trigger_kind="pr",
                status="verified",
                pr_state="merged",
            )
        )
        self.store.record(
            make_outcome(
                "sched-1",
                pr_number=43,
                capability="gitops-policy-health",
                trigger_kind="schedule",
                status="proposed",
                pr_state="open",
            )
        )
        summary = summarize_outcomes(self.store, days=15, host_monthly_usd=100.0, now=FIXED_NOW)
        totals = summary["totals"]
        self.assertEqual(totals["runs_total"], 4)
        self.assertEqual(totals["prs_opened"], 2)
        self.assertEqual(totals["prs_merged_unedited"], 1)
        self.assertEqual(totals["prs_closed"], 0)
        self.assertAlmostEqual(totals["pr_merge_rate"], 0.5)
        gate = summary["by_capability"]["iac-pr-risk-gate"]
        self.assertEqual(gate["prs_opened"], 0)
        self.assertIsNone(gate["pr_merge_rate"])

        card = format_card(summary)
        chat = card["chat"]
        self.assertEqual(chat["schema"], CHAT_SCHEMA)
        self.assertLessEqual(len(chat["headline"]), 150)
        self.assertLessEqual(len(chat["note"]), 300)
        self.assertLessEqual(len(chat["detail"]), 2000)
        for row in chat.get("rows", []):
            if "severity" in row:
                self.assertRegex(row["severity"], SEVERITY_TOKEN_RE)
        self.assertTrue(card["text"])
        self.assertNotIn("\u2014", card["text"])

    def test_zero_spend_and_zero_verified_roi_is_null(self) -> None:
        self.store.record(make_outcome("z1", status="verified", verified=100.0, cost_usd=0.0))
        s_zero_cost = summarize_outcomes(self.store, days=30, host_monthly_usd=0.0, now=FIXED_NOW)
        self.assertIsNone(s_zero_cost["totals"]["verified_roi_ratio"])

        s_zero_ver = summarize_outcomes(self.store, days=30, host_monthly_usd=50.0, now=FIXED_NOW)
        self.assertIsNotNone(s_zero_ver["totals"]["verified_roi_ratio"])
        self.store.record(make_outcome("z1", status="clean", verified=0.0, cost_usd=10.0))
        s_no_ver = summarize_outcomes(self.store, days=30, host_monthly_usd=50.0, now=FIXED_NOW)
        self.assertIsNone(s_no_ver["totals"]["verified_roi_ratio"])

    def test_evidence_packet_and_tamper_detection(self) -> None:
        receipt = {
            "command": "kubectl get ns -o name",
            "exit_code": 0,
            "timestamp": "2026-12-19T11:59:00Z",
            "stdout_sha256": schema.sha256_hex("namespace/default\n"),
            "excerpt": "namespace/default",
        }
        rec = make_outcome(
            "ev-1",
            status="verified",
            pr_state="merged",
            modeled=200.0,
            verified=180.0,
            receipts=[receipt],
        )
        packet = build_evidence_packet(rec, generated_at="2026-12-19T12:00:00Z")
        self.assertEqual(packet["schema"], EVIDENCE_SCHEMA)
        self.assertEqual(packet["impact"]["modeled"]["monthly_usd"], 200.0)
        self.assertEqual(packet["impact"]["verified"]["monthly_usd"], 180.0)
        self.assertTrue(verify_packet(packet))

        tampered = json.loads(json.dumps(packet))
        tampered["impact"]["verified"]["monthly_usd"] = 181.0
        self.assertFalse(verify_packet(tampered))
        ok, reason = verify_packet_reason(tampered)
        self.assertFalse(ok)
        self.assertIn("mismatch", reason)

        md = format_evidence_markdown(packet)
        self.assertIn(packet["packet_sha256"], md)
        self.assertIn(receipt["stdout_sha256"], md)
        self.assertLess(md.index("## Summary"), md.index("<summary>Metadata</summary>"))
        for label in ("Metadata", "Scope", "Command Receipts (1)", "Integrity"):
            self.assertIn(f"<summary>{label}</summary>\n\n", md)
        self.assertNotIn("\u2014", md)

    def test_refinements_trigger_only_noisy_capabilities(self) -> None:
        # Noisy pack: 6 runs -> 3 closed of 4 PRs, 1 edited of 1 merged, 2 errors, 3 repeated findings.
        for idx in range(6):
            self.store.record(
                make_outcome(
                    f"noisy-{idx}",
                    capability="noisy-pack",
                    pr_number=100 + idx,
                    status="error" if idx < 2 else "findings",
                    pr_state="closed" if idx in (0, 1, 2) else ("merged" if idx == 3 else "none"),
                    edited_by_human=(idx == 3),
                    findings_count=1 if idx >= 2 else 0,
                    finding_ids=["noisy.dup.key"] if idx in (2, 4, 5) else None,
                )
            )
        # Healthy pack: 6 clean runs, 2 unedited merged PRs.
        for idx in range(6):
            self.store.record(
                make_outcome(
                    f"ok-{idx}",
                    capability="healthy-pack",
                    pr_number=200 + idx,
                    status="verified",
                    pr_state="merged" if idx < 2 else "none",
                )
            )
        # Low-run pack: 2 errored runs (below min_runs=5).
        for idx in range(2):
            self.store.record(
                make_outcome(f"low-{idx}", capability="low-pack", status="error", pr_state="closed")
            )

        report = detect_refinements(self.store, days=30, min_runs=5, now=FIXED_NOW)
        self.assertEqual(report["schema"], REFINEMENT_SCHEMA)
        self.assertEqual(report["capabilities_evaluated"], 2)
        self.assertEqual(report["capabilities_skipped_low_runs"], 1)
        self.assertEqual(len(report["proposals"]), 1)
        prop = report["proposals"][0]
        self.assertEqual(prop["capability"], "noisy-pack")
        codes = {item["code"] for item in prop["triggers"]}
        self.assertEqual(
            codes,
            {
                "high_pr_close_rate",
                "high_human_edit_rate",
                "high_error_rate",
                "repeated_unresolved_findings",
            },
        )
        self.assertEqual(prop["target_criteria_path"], ".kube-agents/criteria/noisy-pack.yaml")
        parsed_yaml = yaml.safe_load(prop["suggested_criteria_yaml"])
        self.assertEqual(parsed_yaml["capability"], "noisy-pack")
        self.assertIn("+++ b/.kube-agents/criteria/noisy-pack.yaml", prop["suggested_criteria_patch"])
        self.assertIn("noisy.dup.key", prop["pr_body_markdown"])
        self.assertTrue(prop["pr_title"].startswith("Tighten Noisy Pack rules ("))
        self.assertIn("## Why this matters", prop["pr_body_markdown"])
        self.assertIn("## Risk and rollback", prop["pr_body_markdown"])
        self.assertIn("Revert this PR to restore default thresholds", prop["pr_body_markdown"])
        self.assertIn("<details>\n<summary>", prop["pr_body_markdown"])
        self.assertIn("\n\n</details>", prop["pr_body_markdown"])
        self.assertNotIn("\u2014", prop["pr_body_markdown"])
        self.assertIn("noisy-pack", format_refinements_markdown(report))


class ServerAndCLITests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "srv.db"
        self.jsonl_path = Path(self.tmp.name) / "srv.jsonl"

    def _request(
        self, port: int, method: str, path: str, body: bytes | None = None, token: str | None = None
    ) -> tuple[int, bytes, dict[str, str]]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        headers: dict[str, str] = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body))
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read(), {k.lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()

    def test_server_endpoints_auth_and_body_limit(self) -> None:
        test_token = "unit-bearer-value"
        with mock.patch.dict(os.environ, {LEDGER_AUTH_TOKEN_ENV: test_token}):
            httpd = create_server(
                self.db_path,
                host="127.0.0.1",
                port=0,
                host_monthly_usd=30.0,
                jsonl_path=self.jsonl_path,
                max_workers=2,
                max_body_bytes=4096,
            )
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                status, raw, _ = self._request(port, "GET", "/healthz")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)["status"], "ok")

                status, _, _ = self._request(port, "GET", "/api/value")
                self.assertEqual(status, 401)
                status, _, _ = self._request(port, "GET", "/api/value", token="wrong")
                self.assertEqual(status, 401)

                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                rec = make_outcome(
                    "http-1", timestamp=now_iso, status="verified", verified=120.0, cost_usd=10.0
                )
                status, raw, _ = self._request(
                    port, "POST", "/api/runs", json.dumps(rec).encode("utf-8"), token=test_token
                )
                self.assertEqual(status, 201)
                self.assertEqual(json.loads(raw)["action"], "inserted")

                status, raw, _ = self._request(
                    port, "POST", "/api/runs", json.dumps(rec).encode("utf-8"), token=test_token
                )
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)["action"], "unchanged")

                status, _, _ = self._request(
                    port, "POST", "/api/runs", b"{" + b" " * 5000 + b"}", token=test_token
                )
                self.assertEqual(status, 413)

                status, raw, _ = self._request(port, "GET", "/api/value", token=test_token)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)["totals"]["verified_monthly_usd"], 120.0)

                status, raw, _ = self._request(port, "GET", "/api/value/export.csv", token=test_token)
                self.assertEqual(status, 200)
                self.assertIn("TOTAL", raw.decode("utf-8"))

                status, raw, _ = self._request(port, "GET", "/api/value/export.md", token=test_token)
                self.assertEqual(status, 200)
                self.assertIn("Outcome and Value Summary", raw.decode("utf-8"))

                status, raw, _ = self._request(
                    port, "GET", "/api/runs/http-1/evidence", token=test_token
                )
                self.assertEqual(status, 200)
                self.assertTrue(verify_packet(json.loads(raw)))

                status, _, _ = self._request(
                    port, "GET", "/api/runs/missing/evidence", token=test_token
                )
                self.assertEqual(status, 404)

                status, raw, _ = self._request(
                    port, "GET", "/api/refinements?min_runs=1", token=test_token
                )
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)["schema"], REFINEMENT_SCHEMA)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

    def test_fleet_query_summary_to_ledger_without_transcribing_output(self) -> None:
        from agentic.fleet_query import query_k8s

        raw = b'{"items":[{"metadata":{"name":"not-in-the-ledger"}}]}\n'
        result = query_k8s(resource="pods", contexts=["ctx-private"], summary=True,
                           runner=lambda *_: (0, raw, b"private-stderr", 3))
        self.assertIn("receipt_bundle", result)
        bundle = result["receipt_bundle"]
        outcome = make_outcome("fleet-cli", status="clean", receipts=[{"command": "unsupported", "exit_code": 0}])
        outcome["receipt_bundles"] = [bundle]
        for action in ("inserted", "unchanged"):
            out = io.StringIO()
            with mock.patch("sys.stdin", io.StringIO(json.dumps(outcome))), redirect_stdout(out):
                self.assertEqual(main(["record", "--db", str(self.db_path), "--input", "-"]), 0)
            self.assertEqual(json.loads(out.getvalue())["action"], action)
        with closing(OutcomeStore(self.db_path)) as store:
            packet = build_evidence_packet(store.get_run("fleet-cli"))
        self.assertTrue(verify_packet(packet))
        legacy, live = packet["command_receipts"]
        self.assertEqual((legacy["stdout_sha256"], legacy["timestamp"]), ("", ""))
        self.assertEqual(live["stdout_sha256"], schema.sha256_hex(raw.decode()))
        self.assertEqual(live["timestamp"], bundle["receipts"][0]["timestamp"])
        self.assertEqual(packet["receipt_coverage"], {
            "receipts_total": 2, "receipts_with_sha256": 1,
            "receipts_with_timestamp": 1, "receipts_with_excerpt": 0,
        })
        for marker in ("private-stderr", "not-in-the-ledger", "ctx-private", "bundle_sha256"):
            self.assertNotIn(marker, json.dumps(packet))

    def test_receipt_bundle_copy_errors_are_gaps_not_output_or_authority(self) -> None:
        from agentic.fleet_query import query_k8s

        query = query_k8s(resource="pods", contexts=["ctx"], summary=True,
                          runner=lambda *_: (0, b'{"items":[]}', b"", 1))
        self.assertIn("receipt_bundle", query)
        bundle = query["receipt_bundle"]
        changed = dict(bundle, receipts=[dict(bundle["receipts"][0], stdout_sha256="a" * 64)])
        outcome = make_outcome("untrusted", status="clean")
        outcome.pop("command_receipts")
        with closing(OutcomeStore(self.db_path)) as store:
            bad = dict(outcome, receipt_bundles=[changed, query["receipt_summary"]])
            result = store.record(bad, untrusted=True)["record"]
            self.assertEqual(result["command_receipts"], [])
            self.assertIn("2 invalid", str(result["evidence_refs"]))
            good = dict(outcome, receipt_bundles=[bundle])
            with self.assertRaisesRegex(ValidationError, "command_receipts"):
                store.record(good, untrusted=True)
            with self.assertRaises(ValidationError):
                store.record(dict(good, run_id="forged", status="verified"), untrusted=True)
            good["run_id"] = "new"
            self.assertEqual(store.record(good, untrusted=True)["action"], "inserted")
            self.assertEqual(store.record(good, untrusted=True)["action"], "unchanged")

    def test_omitted_evidence_refs_survive_a_gap_on_replay(self) -> None:
        record = make_outcome("keep-refs", evidence_refs=["issue-1"])
        with closing(OutcomeStore(self.db_path)) as store:
            store.record(record, untrusted=True)
            record.pop("evidence_refs")
            record["receipt_bundles"] = [{}]
            replay = store.record(record, untrusted=True)["record"]
            self.assertIn("issue-1", replay["evidence_refs"])
            self.assertEqual(store.record(record, untrusted=True)["action"], "unchanged")

    def test_even_a_recomputed_checksum_cannot_relay_extra_fields_or_malformed_rows(self) -> None:
        row = {"command": "Fleet Query: kubectl (arguments withheld)", "exit_code": 0,
               "stdout_sha256": "f" * 64, "timestamp": "2026-12-24T11:00:00Z"}
        cases = [dict(row, command="private-arguments"), dict(row, excerpt="private-output"),
                 dict(row, exit_code=False), dict(row, exit_code=124), dict(row, timestamp="yesterday"),
                 dict(row, stdout_sha256="missing"), dict(row, stdout_sha256="f" * 63)]
        bundles = []
        for rows in [[case] for case in cases] + [[row] * 9]:
            body = {"receipts": rows, "omitted": 0}
            bundles.append(dict(body, bundle_sha256=schema.sha256_hex(schema.canonical_json(body))))
        with closing(OutcomeStore(self.db_path)) as store:
            record = store.record(dict(make_outcome("invalid"), receipt_bundles=bundles), untrusted=True)["record"]
        self.assertEqual(record["command_receipts"], [])
        self.assertIn("8 invalid", str(record["evidence_refs"]))
        self.assertNotIn("private-", json.dumps(record))

    def test_cli_subcommands(self) -> None:
        rec_file = Path(self.tmp.name) / "in.json"
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec_file.write_text(
            json.dumps(make_outcome("cli-1", timestamp=now_iso, status="verified", verified=90.0)),
            encoding="utf-8",
        )
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["record", "--db", str(self.db_path), "--input", str(rec_file)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["action"], "inserted")

        for fmt in ("json", "md", "csv", "card"):
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["summary", "--db", str(self.db_path), "--format", fmt])
            self.assertEqual(code, 0)
            self.assertTrue(out.getvalue().strip())

        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["evidence", "--db", str(self.db_path), "--run-id", "cli-1"])
        self.assertEqual(code, 0)
        self.assertTrue(verify_packet(json.loads(out.getvalue())))

        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["evidence", "--db", str(self.db_path), "--run-id", "does-not-exist"])
        self.assertEqual(code, 1)

        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["refinements", "--db", str(self.db_path)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["schema"], REFINEMENT_SCHEMA)

        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["prune", "--db", str(self.db_path), "--retention-days", "90"])
        self.assertEqual(code, 0)
        prune_out = json.loads(out.getvalue())
        self.assertIn("runs_deleted", prune_out)
        self.assertEqual(prune_out["checkpoint"]["mode"], "PASSIVE")

    def test_csv_formula_escaping_stdin_and_overload(self) -> None:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec = make_outcome("stdin-1", timestamp=now_iso, capability="=cmd|pack", status="clean")
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(rec))), redirect_stdout(out):
            code = main(["record", "--db", str(self.db_path), "--input", "-"])
        self.assertEqual(code, 0)
        with closing(OutcomeStore(self.db_path)) as csv_store:
            csv_text = format_csv(summarize_outcomes(csv_store))
        self.assertIn("'=cmd|pack", csv_text)

        # Symlink pointing outside source-dir is ignored during import-legacy.
        outside = Path(self.tmp.name) / "outside.json"
        outside.write_text(json.dumps(make_outcome("ext-1", timestamp=now_iso)), encoding="utf-8")
        src = Path(self.tmp.name) / "legacy_sym"
        src.mkdir()
        (src / "escape.json").symlink_to(outside)
        with closing(OutcomeStore(self.db_path)) as sym_store:
            stats = import_legacy_directory(sym_store, src)
            self.assertEqual(stats["files_ignored"], 1)
            self.assertEqual(stats["records_inserted"], 0)
            self.assertIsNone(sym_store.get_run("ext-1"))

        # Saturated admission semaphore answers 503 immediately.
        httpd = create_server(self.db_path, host="127.0.0.1", port=0, max_workers=1)
        port = httpd.server_address[1]
        for _ in range(httpd._max_in_flight):
            self.assertTrue(httpd._admission.acquire(blocking=False))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            status, raw, _ = self._request(port, "GET", "/healthz")
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(raw)["error"], "server_overloaded")
        finally:
            for _ in range(httpd._max_in_flight):
                httpd._admission.release()
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)


class AdversarialRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _request(
        self,
        port: int,
        method: str,
        path: str,
        body: bytes | None = None,
        token: str | None = None,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> tuple[int, bytes, dict[str, str]]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.putrequest(method, path)
        if body is not None:
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(body)))
        if token is not None:
            conn.putheader("Authorization", f"Bearer {token}")
        for k, v in extra_headers or ():
            conn.putheader(k, v)
        conn.endheaders(body)
        try:
            resp = conn.getresponse()
            return resp.status, resp.read(), {k.lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()

    def test_cli_defaults_to_resolved_sibling_outcome_ledger_db(self) -> None:
        session_kv = self.root / "session_kv.db"
        expected_ledger = self.root / "outcome_ledger.db"
        rec_file = self.root / "rec.json"
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec_file.write_text(
            json.dumps(make_outcome("split-1", timestamp=now_iso, status="verified", verified=75.0)),
            encoding="utf-8",
        )
        with mock.patch.dict(
            os.environ,
            {"SESSION_KV_DB_PATH": str(session_kv), "AGENTIC_SHARED_DB": "", "AGENTIC_ISOLATE_DBS": ""},
        ):
            self.assertEqual(resolve_ledger_db_path(session_kv), expected_ledger.resolve())
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(["record", "--input", str(rec_file)]), 0)
            self.assertTrue(expected_ledger.is_file())
            self.assertFalse(session_kv.exists())
            out2 = io.StringIO()
            with redirect_stdout(out2):
                self.assertEqual(main(["summary", "--format", "json"]), 0)
            self.assertEqual(json.loads(out2.getvalue())["totals"]["verified_monthly_usd"], 75.0)

        with mock.patch.dict(os.environ, {"AGENTIC_SHARED_DB": "1"}):
            self.assertEqual(resolve_ledger_db_path(session_kv), session_kv.resolve())
        with mock.patch.dict(os.environ, {"AGENTIC_SHARED_DB": "", "AGENTIC_ISOLATE_DBS": "0"}):
            self.assertEqual(resolve_ledger_db_path(session_kv), session_kv.resolve())

    def test_numeric_bounds_overflow_and_server_400_plus_bind_auth(self) -> None:
        for mut in (
            lambda r: r["impact"].__setitem__("verified_monthly_usd", 1e308),
            lambda r: r["impact"].__setitem__("modeled_monthly_usd", 1e13),
            lambda r: r["impact"].__setitem__("verified_monthly_usd", 10**400),
            lambda r: r["token_usage"].__setitem__("cost_usd", float("-inf")),
            lambda r: r["token_usage"].__setitem__("input_tokens", 10**30),
            lambda r: r["token_usage"].__setitem__("output_tokens", (1 << 53) + 1),
            lambda r: r.__setitem__("command_receipts", [{"command": "x", "exit_code": 10**30}]),
            lambda r: r["pr"].__setitem__("url", "javascript:alert(1)"),
        ):
            rec = make_outcome("bad-num")
            mut(rec)
            with self.assertRaises(ValidationError):
                validate_and_normalize_outcome(rec)

        self.assertEqual(schema.normalize_timestamp("0099-01-01T00:00:00Z"), "0099-01-01T00:00:00Z")

        for raw_env, want in (
            ("", 0.0),
            ("120.5", 120.5),
            ("inf", 0.0),
            ("-inf", 0.0),
            ("nan", 0.0),
            ("-5", 0.0),
            ("1e308", 0.0),
            ("9" * 500, 0.0),
        ):
            with mock.patch.dict(os.environ, {"VALUE_LEDGER_HOST_MONTHLY_USD": raw_env}):
                self.assertEqual(default_host_monthly_usd(), want)

        db_path = self.root / "bounds.db"
        with mock.patch.dict(os.environ, {LEDGER_AUTH_TOKEN_ENV: ""}):
            for host in ("0.0.0.0", "::", "", "10.0.0.1"):
                with self.assertRaises(ValidationError):
                    create_server(db_path, host=host, port=0)

        with mock.patch.dict(os.environ, {LEDGER_AUTH_TOKEN_ENV: "tok"}):
            httpd = create_server(db_path, host="127.0.0.1", port=0)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                huge_body = (
                    '{"schema":"kube-agents.outcome/v1","run_id":"huge-1",'
                    f'"timestamp":"{now_iso}","capability":"cap","trigger_kind":"schedule",'
                    '"status":"clean","impact":{"verified_monthly_usd":' + ("9" * 400) + "}}"
                ).encode("utf-8")
                status, raw, _ = self._request(port, "POST", "/api/runs", huge_body, token="tok")
                self.assertEqual(status, 400)
                self.assertIn("error", json.loads(raw))

                for bad_q in (
                    "/api/value?host_monthly_usd=1e308",
                    "/api/value?host_monthly_usd=inf",
                    "/api/value?days=0",
                    "/api/value?days=3651",
                    "/api/value?pack=../bad",
                    "/api/value/export?format=xml",
                    "/api/value/runs/..%2Fetc/evidence",
                ):
                    status, _, _ = self._request(port, "GET", bad_q, token="tok")
                    self.assertEqual(status, 400, f"expected 400 for {bad_q}")

                status, raw, _ = self._request(port, "GET", "/api/value/refinements", token="tok")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)["schema"], REFINEMENT_SCHEMA)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)

    def test_rollup_overflow_guard_rejects_and_rolls_back(self) -> None:
        store = OutcomeStore(self.root / "overflow.db")
        self.addCleanup(store.close)
        store.record(make_outcome("r1", status="verified", verified=100.0))
        with closing(sqlite3.connect(self.root / "overflow.db")) as conn:
            conn.execute("UPDATE outcome_daily_rollups SET verified_monthly_usd = 1e15")
            conn.commit()
        with self.assertRaises(ValidationError):
            store.record(make_outcome("r2", status="verified", verified=1e12))
        self.assertIsNone(store.get_run("r2"))

    def test_post_prune_tombstones_prevent_double_count_and_allow_late_revert(self) -> None:
        store = OutcomeStore(self.root / "tomb.db")
        self.addCleanup(store.close)
        old_ts = (FIXED_NOW - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec = make_outcome(
            "old-1",
            timestamp=old_ts,
            status="verified",
            pr_state="merged",
            modeled=600.0,
            verified=500.0,
            cost_usd=2.0,
        )
        rec["session_id"] = "sess-old"
        store.record(rec)
        prune = store.prune_old_runs(
            retention_days=90, now_iso=FIXED_NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        self.assertEqual(prune["runs_deleted"], 1)
        self.assertIsNone(store.get_run("old-1"))

        # Exact replay after prune must be unchanged (no double-counting).
        replay = store.record(rec)
        self.assertEqual(replay["action"], "unchanged")
        s1 = summarize_outcomes(store, days=180, now=FIXED_NOW)["totals"]
        self.assertEqual(s1["runs_total"], 1)
        self.assertEqual(s1["verified_monthly_usd"], 500.0)

        # Late revert after prune updates rollup delta cleanly without duplicating run.
        reverted = dict(rec, status="reverted", impact={"verified_monthly_usd": 0.0})
        rev_res = store.record(reverted)
        self.assertEqual(rev_res["action"], "updated")
        s2 = summarize_outcomes(store, days=180, now=FIXED_NOW)["totals"]
        self.assertEqual(s2["runs_total"], 1)
        self.assertEqual(s2["verified_monthly_usd"], 0.0)
        self.assertEqual(s2["modeled_monthly_usd"], 600.0)
        self.assertEqual(s2["runs_by_status"]["reverted"], 1)

        # Replaying late revert again is unchanged.
        self.assertEqual(store.record(reverted)["action"], "unchanged")

    def test_post_merge_url_matches_only_the_github_primary_slug(self) -> None:
        with closing(OutcomeStore(self.root / "post-merge.db")) as store:
            for rid in ("first", "repeat"):
                store.record(make_outcome(rid, status="proposed", pr_state="open"))
            other = make_outcome("other", status="proposed", pr_state="open")
            other["pr"].update(forge="gitlab", url="https://gitlab.com/acme/gitops/-/merge_requests/42")
            store.record(other)
            store.record(make_outcome("review", trigger_kind="pr", pr_state="open"))
            # Post-merge has a repository URL; outcomes use bare owner/repo.
            result = store.sync_pr_outcome("https://github.com/Acme/gitops", 42, "closed",
                                           closed_at="2026-12-19T11:00:00Z")
            self.assertEqual(result["updated_runs"], ["first", "repeat"])
            self.assertEqual(store.get_run("first")["pr"]["state"], "closed")
            self.assertEqual(store.get_run("other")["pr"]["state"], "open")
            self.assertEqual(store.get_run("review")["pr"]["state"], "open")
            self.assertEqual(store.sync_pr_outcome("https://github.com/acme/gitops", 42, "open")["updated"], 2)
            self.assertNotIn("closed_at", store.get_run("first")["pr"])
            self.assertEqual(store.sync_pr_outcome("https://git.example/acme/gitops", 42, "closed")["matched"], 0)

    def test_post_merge_url_matches_pruned_github_proposal(self) -> None:
        with closing(OutcomeStore(self.root / "pruned.db")) as store:
            old = (FIXED_NOW - timedelta(days=100)).strftime(schema.UTC_ISO_FORMAT)
            store.record(make_outcome("pruned", timestamp=old, status="proposed", pr_state="open"))
            store.prune_old_runs(retention_days=90, now_iso=FIXED_NOW.strftime(schema.UTC_ISO_FORMAT))
            result = store.sync_pr_outcome("https://github.com/acme/gitops", 42, "closed")
            self.assertEqual(result["updated_tombstones"], ["pruned"])
            report = summarize_outcomes(store, now=FIXED_NOW, days=180)
            self.assertEqual(report["totals"]["prs_closed"], 1)

    def test_strict_roi_filtering_and_sync_pr_outcome_live_and_pruned(self) -> None:
        store = OutcomeStore(self.root / "roi.db")
        self.addCleanup(store.close)
        for rid, status, pr_state, num in (
            ("p-closed", "proposed", "closed", 1),
            ("e-open", "error", "open", 2),
            ("b-none", "blocked", "none", None),
            ("v-closed", "verified", "closed", 3),
            ("v-open", "verified", "open", 4),
            ("v-merged", "verified", "merged", 5),
            ("v-none", "verified", "none", None),
            ("r-merged", "reverted", "merged", 6),
        ):
            rec = make_outcome(rid, status=status, pr_state=pr_state, verified=100.0)
            if num is not None:
                rec["pr"]["number"] = num
            store.record(rec)

        for days in (30, 180):
            s = summarize_outcomes(store, days=days, now=FIXED_NOW)["totals"]
            self.assertEqual(s["verified_monthly_usd"], 200.0, f"days={days}")

        # Sync PR #5 from verified/merged -> reverted.
        sync_rev = store.sync_pr_outcome(
            "acme/gitops", 5, "merged", reverted_at="2026-12-19T11:00:00Z"
        )
        self.assertEqual(sync_rev["updated"], 1)
        self.assertEqual(
            summarize_outcomes(store, days=30, now=FIXED_NOW)["totals"]["verified_monthly_usd"],
            100.0,
        )
        updated = store.get_run("v-merged")
        assert updated is not None
        self.assertEqual(updated["status"], "reverted")
        self.assertEqual(updated["impact"]["verified_monthly_usd"], 0.0)
        self.assertEqual(updated["pr"]["reverted_at"], "2026-12-19T11:00:00Z")

        # Sync PR #4 (open -> merged, verified $250), then prune, then close via tombstone!
        old_ts = (FIXED_NOW - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
        pr_rec = make_outcome(
            "pr-old", timestamp=old_ts, status="verified", pr_state="merged", verified=250.0
        )
        pr_rec["pr"]["number"] = 99
        store.record(pr_rec)
        store.prune_old_runs(retention_days=90, now_iso=FIXED_NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
        sync_tomb = store.sync_pr_outcome(
            "acme/gitops", 99, "closed", closed_at="2026-12-19T11:30:00Z"
        )
        self.assertEqual(sync_tomb["updated_tombstones"], ["pr-old"])
        self.assertEqual(
            summarize_outcomes(store, days=180, now=FIXED_NOW)["totals"]["verified_monthly_usd"],
            100.0,
        )

    def test_untrusted_and_allow_verified_record_policy(self) -> None:
        store = OutcomeStore(self.root / "policy.db")
        self.addCleanup(store.close)
        with self.assertRaises(ValidationError):
            store.record(make_outcome("u1", status="verified", verified=0.0), untrusted=True)
        with self.assertRaises(ValidationError):
            store.record(make_outcome("u2", status="proposed", verified=10.0), untrusted=True)
        with self.assertRaises(ValidationError):
            store.record(make_outcome("u3", status="verified", verified=0.0), allow_verified=False)

        base = make_outcome(
            "u4",
            status="proposed",
            pr_state="open",
            modeled=100.0,
            receipts=[{"command": "kubectl get pods", "exit_code": 0}],
        )
        base["session_id"] = "sess-a"
        self.assertEqual(store.record(base, untrusted=True)["action"], "inserted")
        self.assertEqual(store.record(base, untrusted=True)["action"], "unchanged")

        # Conflicting status rejected.
        with self.assertRaises(ValidationError):
            store.record(dict(base, status="clean"), untrusted=True)
        # Conflicting receipts rejected.
        with self.assertRaises(ValidationError):
            store.record(
                dict(base, command_receipts=[{"command": "echo forged", "exit_code": 0}]),
                untrusted=True,
            )
        # Different session_id rejected.
        with self.assertRaises(ValidationError):
            store.record(dict(base, session_id="sess-b"), untrusted=True)

        # Reverted -> verified rejected even for trusted record().
        store.record(make_outcome("u5", status="verified", pr_state="merged", verified=50.0))
        store.record(make_outcome("u5", status="reverted", pr_state="merged", verified=0.0))
        with self.assertRaises(ValidationError):
            store.record(make_outcome("u5", status="verified", pr_state="merged", verified=50.0))

    def test_update_run_token_cost_and_honesty_caveats_and_sha256_exports(self) -> None:
        store = OutcomeStore(self.root / "cost.db")
        self.addCleanup(store.close)
        receipt_sha = schema.sha256_hex("ok\n")
        r1 = make_outcome(
            "c1",
            capability="pack-a",
            status="verified",
            pr_state="merged",
            verified=100.0,
            cost_usd=0.0,
            receipts=[{"command": "echo ok", "exit_code": 0, "stdout_sha256": receipt_sha}],
        )
        r1["session_id"] = "sess-shared"
        r2 = make_outcome("c2", capability="pack-b", status="clean", cost_usd=0.0)
        r2["session_id"] = "sess-shared"
        store.record(r1)
        store.record(r2)

        # Unattributed + host=0.0 must say Untracked, never bare $0.00.
        s0 = summarize_outcomes(store, days=30, host_monthly_usd=0.0, now=FIXED_NOW)
        md0 = format_markdown(s0)
        self.assertIn("Untracked (token costs not recorded on runs)", md0)
        self.assertIn("Untracked (LLM untracked; host baseline unset)", md0)
        self.assertRegex(s0["report_sha256"], schema.SHA256_HEX_RE)
        self.assertRegex(s0["evidence_sha256"], schema.SHA256_HEX_RE)
        self.assertIn(s0["report_sha256"], md0)
        self.assertIn(s0["evidence_sha256"], md0)
        self.assertIn(receipt_sha, md0)

        csv0 = format_csv(s0)
        rows0 = list(csv.DictReader(io.StringIO(csv0)))
        self.assertEqual(rows0[-1]["llm_cost_source"], "unattributed")
        self.assertEqual(rows0[-1]["llm_cost_usd"], "")
        self.assertEqual(rows0[-1]["report_sha256"], s0["report_sha256"])
        self.assertEqual(rows0[-1]["evidence_sha256"], s0["evidence_sha256"])
        self.assertIn(receipt_sha, rows0[-1]["receipt_sha256s"])

        # Deterministic report_sha256 across calls.
        s0_again = summarize_outcomes(store, days=30, host_monthly_usd=0.0, now=FIXED_NOW)
        self.assertEqual(s0["report_sha256"], s0_again["report_sha256"])

        # Pack filter restricts summary.
        s_pack = summarize_outcomes(store, days=30, pack="pack-a", now=FIXED_NOW)
        self.assertEqual(list(s_pack["by_capability"].keys()), ["pack-a"])
        self.assertEqual(s_pack["window"]["pack"], "pack-a")

        # Update single run by run_id -> partial attribution surfaced.
        upd1 = store.update_run_token_cost("c1", 4.0, input_tokens=500, output_tokens=100)
        self.assertEqual(upd1["matched_by"], "run_id")
        self.assertEqual(upd1["updated"], 1)
        s_partial = summarize_outcomes(store, days=30, host_monthly_usd=10.0, now=FIXED_NOW)
        self.assertEqual(s_partial["totals"]["llm_cost_source"], "partial")
        self.assertIn("partial: 1/2 runs have token cost", format_markdown(s_partial))
        self.assertEqual(
            list(csv.DictReader(io.StringIO(format_csv(s_partial))))[-1]["llm_cost_source"],
            "partial",
        )

        # Update by session_id splits total across both runs without double-counting.
        upd_sess = store.update_run_token_cost("sess-shared", 10.0)
        self.assertEqual(upd_sess["matched_by"], "session_id")
        self.assertEqual(upd_sess["updated"], 2)
        s_full = summarize_outcomes(store, days=30, now=FIXED_NOW)["totals"]
        self.assertEqual(s_full["llm_cost_source"], "attributed")
        self.assertAlmostEqual(s_full["llm_cost_usd"], 10.0, places=4)
        self.assertEqual(s_full["runs_with_cost"], 2)

    def test_atomic_legacy_migration_preserves_pruned_rollups_and_recovers_partial(self) -> None:
        legacy = self.root / "session_kv.db"
        target = self.root / "outcome_ledger.db"
        old_store = OutcomeStore(legacy)
        old_ts = (FIXED_NOW - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old_store.record(
            make_outcome("leg-pruned", timestamp=old_ts, status="verified", pr_state="merged", verified=100.0)
        )
        old_store.record(
            make_outcome("leg-live-1", status="verified", pr_state="merged", verified=40.0)
        )
        old_store.record(
            make_outcome("leg-live-2", status="verified", pr_state="merged", verified=60.0)
        )
        old_store.prune_old_runs(retention_days=90, now_iso=FIXED_NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
        old_store.close()

        # Simulate partial prior migration where dst already contains leg-live-1 without marker.
        new_store = OutcomeStore(target)
        self.addCleanup(new_store.close)
        new_store.record(
            make_outcome("leg-live-1", status="verified", pr_state="merged", verified=40.0)
        )
        res = migrate_legacy_ledger(legacy, target, new_store)
        self.assertTrue(res["migrated"])
        totals = summarize_outcomes(new_store, days=180, now=FIXED_NOW)["totals"]
        self.assertEqual(totals["runs_total"], 3)
        self.assertAlmostEqual(totals["verified_monthly_usd"], 200.0, places=4)

        # Second call is skipped via migration_meta marker.
        res2 = migrate_legacy_ledger(legacy, target, new_store)
        self.assertFalse(res2["migrated"])
        self.assertEqual(res2["reason"], "already_migrated")

    def test_sqlite_journal_mode_env_var(self) -> None:
        with mock.patch.dict(os.environ, {"SQLITE_JOURNAL_MODE": "DELETE"}):
            store = OutcomeStore(self.root / "del.db")
            self.addCleanup(store.close)
            self.assertEqual(store.journal_mode(), "delete")
        with mock.patch.dict(os.environ, {"SQLITE_JOURNAL_MODE": "INVALID_MODE"}):
            with self.assertRaises(ValidationError):
                OutcomeStore(self.root / "bad_mode.db")

    def test_evidence_verify_checks_content_sha_and_handles_unserializable(self) -> None:
        packet = build_evidence_packet(
            make_outcome(
                "ev-hard",
                receipts=[{"command": "echo hi", "exit_code": 0, "excerpt": "```\n</details>"}],
            )
        )
        md = format_evidence_markdown(packet)
        self.assertIn("````text", md)
        self.assertNotIn("\n</details>\n````", md)

        tampered = json.loads(json.dumps(packet))
        tampered["run_content_sha256"] = "0" * 64
        tampered["packet_sha256"] = schema.sha256_hex(
            schema.canonical_json({k: v for k, v in tampered.items() if k != "packet_sha256"})
        )
        ok, reason = verify_packet_reason(tampered)
        self.assertFalse(ok)
        self.assertIn("run_content_sha256", reason)

        bad_obj = dict(packet, extra=object())
        ok2, _ = verify_packet_reason(bad_obj)
        self.assertFalse(ok2)


if __name__ == "__main__":
    unittest.main()
