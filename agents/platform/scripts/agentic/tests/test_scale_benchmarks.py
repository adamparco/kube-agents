"""Hermetic 1,000-5,000 cluster scale benchmark tests for ``agentic`` and sweeps.

Stdlib + repo modules only (no ``pytest``, ``fastapi``, ``mcp``, or network).
Run with::

    PYTHONPATH=agents/platform/scripts python3 -m unittest \
        agents/platform/scripts/agentic/tests/test_scale_benchmarks.py

Set ``SCALE_FACTOR`` (default ``1``; e.g. ``7`` for nightly 700k-run /
3.5M-finding ledger runs) to scale the ledger seeding benchmark.
"""

from __future__ import annotations

import contextlib
import gc
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parents[1]
PLATFORM_DIR = SCRIPTS_DIR.parent
REPO_ROOT = PLATFORM_DIR.parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import automerge_eligibility  # noqa: E402
import forge  # noqa: E402
import forge_budget  # noqa: E402
import github_scan_gate as gsg  # noqa: E402
import vcs_broker  # noqa: E402
from agentic import runtime_bridge  # noqa: E402
from agentic.capabilities import blueprint as cap_blueprint  # noqa: E402
from agentic.capabilities import runner as cap_runner  # noqa: E402
from agentic.fleet_query import cli as fq_cli  # noqa: E402
from agentic.fleet_query import discovery as fq_discovery  # noqa: E402
from agentic.fleet_query import k8s as fq_k8s  # noqa: E402
from agentic.ledger import aggregator as ledger_aggregator  # noqa: E402
from agentic.ledger import refinement as ledger_refinement  # noqa: E402
from agentic.ledger import schema as ledger_schema  # noqa: E402
from agentic.ledger import store as ledger_store  # noqa: E402
from agentic.signals import schema as sig_schema  # noqa: E402
from agentic.signals import storm as sig_storm  # noqa: E402
from agentic.verify import contract as verify_contract  # noqa: E402
from agentic.verify import gate as verify_gate  # noqa: E402
from agentic.verify import invariants as verify_invariants  # noqa: E402
from agentic.verify import killswitch as verify_killswitch  # noqa: E402
from agentic.verify import render as verify_render  # noqa: E402

NEW_CRON_JOB_IDS: tuple[str, ...] = (
    "backup-dr-readiness",
    "burst-aware-gpu-tpu-efficiency",
    "cert-and-secret-expiry",
    "cve-advisory-triage",
    "extended-channel-and-cuds",
    "gitops-policy-health",
    "golden-blueprint-drift",
    "ingress-to-gateway-migration",
    "kube-system-addon-guard",
    "maintenance-policy-precedence",
    "networking-hygiene-audit",
    "observability-bill-shock",
    "standard-to-autopilot-migration",
    "storage-csi-guard",
    "working-set-rightsizing",
)

# Pre-existing upstream enabled LLM job pairs (present at branch base a39c84c09)
# that fire within 15 minutes of each other on the same UTC day. No pair
# involving any of the 15 new jobs is permitted here.
PREEXISTING_LEGACY_CLOSE_PAIRS: frozenset[tuple[int, str, str]] = frozenset(
    {
        (1, "gce-compute-fleet-audit", "fleet-wide-cost-analysis"),
        (1, "fleet-wide-cost-analysis", "gcp-networking-fabric-audit"),
        (6, "obtainability-audit", "upgrade-readiness-weekly-brief"),
    }
)


def _scale_factor() -> int:
    raw = os.environ.get("SCALE_FACTOR", "1").strip()
    if not raw:
        return 1
    try:
        value = int(raw)
    except ValueError:
        return 1
    return max(1, value)


def _report(name: str, **metrics: Any) -> None:
    parts = [f"{key}={value}" for key, value in metrics.items()]
    print(f"[scale] {name}: " + ", ".join(parts), flush=True)


def _assert_no_full_table_scan(
    testcase: unittest.TestCase, label: str, details: list[str]
) -> None:
    testcase.assertTrue(details, f"{label}: empty EXPLAIN QUERY PLAN")
    for line in details:
        upper = line.upper()
        # SQLite reports covering index/table scans starting with "SCAN <table>".
        # Allow SEARCH/USING INDEX and virtual/subquery scans only.
        if upper.startswith("SCAN ") and "SUBQUERY" not in upper:
            testcase.fail(f"{label}: unexpected full table scan in plan: {line!r}")


def _make_signal(
    *,
    source: str,
    kind: str,
    state: str,
    severity: str,
    dedupe_id: str,
    cluster: str,
    location: str,
    namespace: str,
    workload: str,
    reason: str,
    nonce: str = "",
) -> dict[str, Any]:
    episode_key = sig_schema.compute_episode_key(kind, source, dedupe_id)
    target = {
        "project": "proj-scale",
        "location": location,
        "cluster": cluster,
        "namespace": namespace,
        "kind": "Pod",
        "workload": workload,
        "node": "",
    }
    return {
        "signal_id": sig_schema.sha256_hex(f"{episode_key}|{state}|{nonce}")[:16],
        "episode_key": episode_key,
        "fold_key": sig_schema.compute_fold_key(target),
        "source": source,
        "adapter": "alertmanager",
        "kind": kind,
        "state": state,
        "severity": severity,
        "reason": reason,
        "title": f"{reason} on {cluster}/{workload}",
        "target": target,
        "labels": {},
        "owner": sig_schema.empty_owner(),
    }


def _run_git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Scale Bench",
        "GIT_AUTHOR_EMAIL": "bench@example.test",
        "GIT_COMMITTER_NAME": "Scale Bench",
        "GIT_COMMITTER_EMAIL": "bench@example.test",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _expand_cron_dow(field: str) -> list[int]:
    if field == "*":
        return list(range(7))
    days: set[int] = set()
    for part in field.split(","):
        if "-" in part:
            start_s, end_s = part.split("-", 1)
            for val in range(int(start_s), int(end_s) + 1):
                days.add(val % 7)
        else:
            days.add(int(part) % 7)
    return sorted(days)


def _expand_cron_field(field: str, lo: int, hi: int) -> list[int]:
    values: set[int] = set()
    for part in field.split(","):
        step = 1
        base = part
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = int(step_s)
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            start_s, end_s = base.split("-", 1)
            start, end = int(start_s), int(end_s)
        else:
            val = int(base)
            start, end = val, val
        values.update(range(start, end + 1, step))
    return sorted(values)


def _cron_minutes_by_dow(expr: str) -> dict[int, list[int]]:
    minute_f, hour_f, _dom_f, _mon_f, dow_f = expr.strip().split()
    minutes = _expand_cron_field(minute_f, 0, 59)
    hours = _expand_cron_field(hour_f, 0, 23)
    dows = _expand_cron_dow(dow_f)
    day_minutes = sorted(h * 60 + m for h in hours for m in minutes)
    return {dow: list(day_minutes) for dow in dows}


class TestScaleBenchmarks(unittest.TestCase):
    """Hermetic 1,000-5,000 cluster scale and latency benchmarks."""

    def test_fleet_query_k8s_5k_summary_and_cache(self) -> None:
        total_clusters = 5_000
        failing_every = 200  # 25 failing clusters (0.5%)
        pages_per_cluster = 5
        pods_per_page = 2

        contexts = [
            f"gke_proj-{i % 50:03d}_us-central1_cluster-{i:04d}"
            for i in range(total_clusters)
        ]
        failing_set = {
            contexts[i] for i in range(0, total_clusters, failing_every)
        }
        self.assertEqual(len(failing_set), 25)

        # Pre-encode paginated pod responses once to measure fleet_query overhead,
        # not Python dict allocation inside the mock.
        page_payloads: dict[str, bytes] = {}
        for page_idx in range(pages_per_cluster):
            token = "" if page_idx == 0 else f"p{page_idx}"
            next_token = "" if page_idx == pages_per_cluster - 1 else f"p{page_idx + 1}"
            meta = {"continue": next_token} if next_token else {}
            items = [
                {
                    "metadata": {"name": f"pod-{page_idx}-{j}", "namespace": "default"},
                    "status": {"phase": "Running"},
                }
                for j in range(pods_per_page)
            ]
            page_payloads[token] = json.dumps(
                {"apiVersion": "v1", "kind": "PodList", "metadata": meta, "items": items},
                separators=(",", ":"),
            ).encode("utf-8")

        call_lock = threading.Lock()
        called_clusters: set[str] = set()
        call_count = 0

        def fake_runner(argv: Any, _timeout: float) -> tuple[int, bytes, bytes, int]:
            nonlocal call_count
            ctx = ""
            raw_url = argv[-1]
            for arg in argv:
                if arg.startswith("--context="):
                    ctx = arg[len("--context=") :]
                    break
            with call_lock:
                called_clusters.add(ctx)
                call_count += 1
            if ctx in failing_set:
                return 1, b"", b"connection refused", 1
            cont = ""
            if "continue=" in raw_url:
                cont = raw_url.split("continue=", 1)[1].split("&", 1)[0]
            return 0, page_payloads[cont], b"", 1

        real_query_k8s = fq_k8s.query_k8s

        def wrapped_query_k8s(**kwargs: Any) -> dict[str, Any]:
            kwargs["runner"] = fake_runner
            kwargs["environ"] = {}
            return real_query_k8s(**kwargs)

        with tempfile.TemporaryDirectory(prefix="scale-fq-") as tmp_str:
            tmp = Path(tmp_str)
            clusters_file = tmp / "clusters.txt"
            clusters_file_text = "\n".join(contexts) + "\n"
            clusters_file.write_text(clusters_file_text, encoding="utf-8")
            # Confirm the file exceeds Linux MAX_ARG_STRLEN (128 KiB).
            self.assertGreater(len(clusters_file_text.encode("utf-8")), 131_072)
            cache_dir = tmp / "cache"

            argv = [
                "k8s",
                "--resource",
                "pods",
                "--clusters-file",
                str(clusters_file),
                "--summary",
                "--compact",
                "--max-output-bytes",
                "131072",
                "--cache-dir",
                str(cache_dir),
                "--cache-ttl",
                "300",
                "--max-workers",
                "8",
                "--max-retries",
                "0",
                "--total-timeout",
                "0",
            ]

            with mock.patch.object(fq_cli, "query_k8s", side_effect=wrapped_query_k8s):
                buf1 = io.StringIO()
                t0 = time.perf_counter()
                with contextlib.redirect_stdout(buf1):
                    rc1 = fq_cli.main(argv)
                t_run1 = time.perf_counter() - t0
                out1 = buf1.getvalue()
                calls_run1 = call_count
                clusters_run1 = set(called_clusters)

                called_clusters.clear()
                call_count = 0
                buf2 = io.StringIO()
                t1 = time.perf_counter()
                with contextlib.redirect_stdout(buf2):
                    rc2 = fq_cli.main(argv)
                t_run2 = time.perf_counter() - t1
                out2 = buf2.getvalue()
                calls_run2 = call_count
                clusters_run2 = set(called_clusters)

            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            bytes1 = len(out1.encode("utf-8"))
            bytes2 = len(out2.encode("utf-8"))
            self.assertLessEqual(bytes1, 131_072)
            self.assertLessEqual(bytes2, 131_072)
            self.assertEqual(out1.count("\n"), 1)
            self.assertEqual(out2.count("\n"), 1)

            payload1 = json.loads(out1)
            payload2 = json.loads(out2)
            self.assertEqual(payload1["clusters_total"], total_clusters)
            self.assertEqual(payload1["clusters_succeeded"], 4_975)
            self.assertEqual(payload1["clusters_failed"], 25)
            self.assertNotIn("rows", payload1)
            self.assertTrue(payload1.get("receipts_omitted"))
            self.assertEqual(
                payload1["receipt_summary"]["count"],
                4_975 * pages_per_cluster + 25,
            )
            self.assertEqual(
                payload1["items_matched"],
                4_975 * pages_per_cluster * pods_per_page,
            )
            self.assertEqual(len(clusters_run1), total_clusters)
            self.assertEqual(calls_run1, 4_975 * pages_per_cluster + 25)

            # Second run must hit per-cluster cache for all 4,975 healthy clusters.
            self.assertEqual(clusters_run2, failing_set)
            self.assertEqual(calls_run2, 25)
            self.assertEqual(payload2["aggregates"]["cache_hits"], 4_975)
            self.assertEqual(payload2["aggregates"]["cache_misses"], 25)
            hit_rate = payload2["aggregates"]["cache_hits"] / total_clusters
            self.assertAlmostEqual(hit_rate, 0.995, places=6)

            # Verify --clusters-file load and --shard 0/10..9/10 disjoint partition.
            loaded = fq_discovery.load_clusters_file(str(clusters_file))
            self.assertEqual(len(loaded), total_clusters)
            union_ctx: set[str] = set()
            shard_sizes: list[int] = []
            for idx in range(10):
                shard = fq_discovery.shard_targets(loaded, f"{idx}/10")
                shard_ctx = {t.context for t in shard}
                self.assertTrue(shard_ctx, f"shard {idx}/10 is empty")
                self.assertFalse(union_ctx & shard_ctx, f"shard {idx}/10 overlaps")
                union_ctx.update(shard_ctx)
                shard_sizes.append(len(shard_ctx))
            self.assertEqual(len(union_ctx), total_clusters)
            self.assertEqual(union_ctx, set(contexts))

            self.assertLess(t_run1, 45.0)
            self.assertLess(t_run2, 15.0)
            _report(
                "fleet_query_k8s_5k",
                run1_s=f"{t_run1:.3f}",
                run2_s=f"{t_run2:.3f}",
                run1_calls=calls_run1,
                run2_calls=calls_run2,
                cache_hit_pct=f"{hit_rate * 100:.1f}%",
                stdout1_bytes=bytes1,
                stdout2_bytes=bytes2,
                clusters_file_bytes=len(clusters_file_text.encode("utf-8")),
                shard_min_max=f"{min(shard_sizes)}..{max(shard_sizes)}",
            )

    def test_blueprint_diff_5k_clusters_200_exceptions(self) -> None:
        num_clusters = 5_000
        num_fields = 20
        num_cohorts = 10
        num_exceptions = 200
        regions = (
            "us-central1",
            "us-east1",
            "us-west1",
            "europe-west1",
            "asia-east1",
        )
        envs = ("prod", "staging")

        defaults = {f"field_{f:02d}": f"default-{f:02d}" for f in range(num_fields)}
        cohorts = []
        for c_idx in range(num_cohorts):
            env = envs[c_idx // len(regions)]
            region = regions[c_idx % len(regions)]
            cohorts.append(
                {
                    "name": f"cohort-{c_idx}",
                    "match": {"env": env, "region": region},
                    "set": {f"field_{c_idx:02d}": f"cohort-{c_idx}-val"},
                }
            )
        blueprint_raw = {
            "defaults": defaults,
            "cohorts": cohorts,
            "required_fields": ["field_00"],
        }
        blueprint, bp_errs = cap_blueprint.validate_blueprint_data(blueprint_raw)
        self.assertEqual(bp_errs, [])

        # 200 glob exceptions: exc-e covers clusters c-{e:03d}* (10 clusters each = 2,000 total).
        exceptions = [
            {
                "id": f"exc-{e:03d}",
                "field": f"field_{e % num_fields:02d}",
                "clusters": [f"c-{e:03d}*"],
                "reason": "approved staged migration",
                "owner": "platform-team",
                "expires_at": "2099-01-01T00:00:00Z",
            }
            for e in range(num_exceptions)
        ]
        intent, intent_errs = cap_blueprint.validate_intent_data({"exceptions": exceptions})
        self.assertEqual(intent_errs, [])

        facts_list: list[dict[str, Any]] = []
        for i in range(num_clusters):
            c_idx = i % num_cohorts
            env = envs[c_idx // len(regions)]
            region = regions[c_idx % len(regions)]
            entry: dict[str, Any] = {
                "cluster": f"c-{i:04d}",
                "region": region,
                "labels": {"env": env},
                **defaults,
            }
            entry[f"field_{c_idx:02d}"] = f"cohort-{c_idx}-val"
            if i < 2_000:
                exc_idx = i // 10
                entry[f"field_{exc_idx % num_fields:02d}"] = "excepted-override"
            else:
                entry[f"field_{i % num_fields:02d}"] = "drifted-value"
            facts_list.append(entry)

        now_dt = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        t0 = time.perf_counter()
        report = cap_blueprint.diff_blueprint(
            blueprint, facts_list, intent=intent, now=now_dt
        )
        t_diff = time.perf_counter() - t0

        t1 = time.perf_counter()
        summarized = cap_blueprint.summarize_diff(
            report, only_drifted=True, limit=100, group_by="field"
        )
        t_sum = time.perf_counter() - t1

        summary_bytes = len(
            json.dumps(summarized, separators=(",", ":")).encode("utf-8")
        )
        expected_summary = {
            "compliant": num_clusters * num_fields - 5_000,
            "drifted": 3_000,
            "excepted": 2_000,
            "expired_exceptions": 0,
            "unevaluated": 0,
        }
        self.assertEqual(report["clusters_evaluated"], num_clusters)
        self.assertEqual(report["summary"], expected_summary)
        self.assertEqual(summarized["summary"], expected_summary)
        self.assertEqual(summarized["clusters_evaluated"], num_clusters)
        self.assertEqual(len(summarized["drifted"]), 100)
        self.assertTrue(summarized["truncated"])
        self.assertNotIn("compliant", summarized)
        self.assertNotIn("clusters", summarized)
        self.assertNotIn("excepted", summarized)
        self.assertEqual(sum(summarized[cap_blueprint.OUT_GROUPS].values()), 3_000)
        self.assertLessEqual(summary_bytes, 65_536)
        self.assertLess(t_diff + t_sum, 10.0)
        _report(
            "blueprint_diff_5k",
            diff_s=f"{t_diff:.3f}",
            summarize_s=f"{t_sum:.4f}",
            summary_bytes=summary_bytes,
            compliant=expected_summary["compliant"],
            drifted=expected_summary["drifted"],
            excepted=expected_summary["excepted"],
        )

    def test_signals_outage_50k_burst_and_500_resolved(self) -> None:
        base_ts = 1_766_400_000.0
        zones = ("us-central1-a", "us-central1-b", "us-central1-c")

        with tempfile.TemporaryDirectory(prefix="scale-sig-") as tmp_str:
            tmp = Path(tmp_str)
            storm_db = tmp / "signals_storm.db"
            cfg = sig_storm.StormConfig(
                budget_per_hour=60,
                per_cluster_budget_per_hour=12,
                fleet_budget_per_hour=240,
                resolved_budget_per_hour=30,
                fleet_resolved_budget_per_hour=120,
                correlation_window_seconds=300,
                cluster_correlation_threshold=3,
                stale_firing_retention_seconds=1_209_600,
                prune_interval_seconds=60,
                prune_batch_limit=1_000,
            )

            # 1. 50,000 firing alerts across 1,000 clusters in 1 region in batches of 100.
            controller = sig_storm.StormController(db_path=storm_db, config=cfg)
            try:
                decisions: Counter[str] = Counter()
                folded_children: list[dict[str, Any]] = []
                parent_keys: list[str] = []
                batch: list[dict[str, Any]] = []
                t0 = time.perf_counter()
                for wave in range(50):
                    workload = f"node-agent-{wave % 5}"
                    for c_idx in range(1_000):
                        cluster = f"c-{c_idx:04d}"
                        sig = _make_signal(
                            source="alertmanager",
                            kind="alert",
                            state=sig_schema.STATE_FIRING,
                            severity=sig_schema.SEVERITY_CRITICAL,
                            dedupe_id=f"{cluster}:{workload}:RegionalNetworkLoss",
                            cluster=cluster,
                            location=zones[c_idx % len(zones)],
                            namespace="kube-system",
                            workload=workload,
                            reason="RegionalNetworkLoss",
                            nonce=str(wave),
                        )
                        batch.append(sig)
                        if len(batch) == 100:
                            res = controller.evaluate_batch(batch, now=base_ts + wave * 0.5)
                            for s_item, dec in zip(batch, res):
                                decisions[dec.decision] += 1
                                if dec.decision == sig_schema.DECISION_DISPATCH:
                                    parent_keys.append(s_item["episode_key"])
                                elif (
                                    dec.decision == sig_schema.DECISION_FOLDED
                                    and len(folded_children) < 500
                                ):
                                    folded_children.append(s_item)
                            batch.clear()
                self.assertFalse(batch)
                t_burst = time.perf_counter() - t0

                self.assertEqual(sum(decisions.values()), 50_000)
                self.assertLessEqual(decisions[sig_schema.DECISION_DISPATCH], 10)
                self.assertGreaterEqual(decisions[sig_schema.DECISION_FOLDED], 998)
                self.assertTrue(parent_keys)
                primary_parent = controller.get_episode(parent_keys[0])
                self.assertIsNotNone(primary_parent)
                self.assertEqual(primary_parent["affected_cluster_count"], 1_000)

                # 2. Resolving 500 folded children emits 0 resolved-update decisions.
                self.assertEqual(len(folded_children), 500)
                child_resolves = [
                    {**child, "state": sig_schema.STATE_RESOLVED, "signal_id": f"res-{idx:04d}"}
                    for idx, child in enumerate(folded_children)
                ]
                child_res_decisions = Counter(
                    dec.decision
                    for start in range(0, 500, 100)
                    for dec in controller.evaluate_batch(
                        child_resolves[start : start + 100], now=base_ts + 40.0
                    )
                )
                self.assertEqual(child_res_decisions[sig_schema.DECISION_RESOLVED_UPDATE], 0)

                # 3. 1 noisy cluster capped by per_cluster_budget_per_hour (12) without
                # starving a healthy sibling cluster.
                noisy_batch = [
                    _make_signal(
                        source="noisy-src",
                        kind="alert",
                        state=sig_schema.STATE_FIRING,
                        severity=sig_schema.SEVERITY_WARNING,
                        dedupe_id=f"noisy-{i}",
                        cluster="noisy-c0",
                        location="us-east1-b",
                        namespace="kube-system",
                        workload=f"w-{i}",
                        reason=f"UniqueNoisyReason{i}",
                    )
                    for i in range(30)
                ]
                noisy_res = controller.evaluate_batch(noisy_batch, now=base_ts + 45.0)
                noisy_counts = Counter(d.decision for d in noisy_res)
                self.assertEqual(noisy_counts[sig_schema.DECISION_DISPATCH], 12)
                self.assertEqual(noisy_counts[sig_schema.DECISION_RATE_LIMITED], 18)

                healthy_sig = _make_signal(
                    source="noisy-src",
                    kind="alert",
                    state=sig_schema.STATE_FIRING,
                    severity=sig_schema.SEVERITY_WARNING,
                    dedupe_id="healthy-0",
                    cluster="healthy-c1",
                    location="us-east1-b",
                    namespace="kube-system",
                    workload="w-ok",
                    reason="UniqueHealthyReason0",
                )
                self.assertEqual(
                    controller.evaluate(healthy_sig, now=base_ts + 46.0).decision,
                    sig_schema.DECISION_DISPATCH,
                )

                # 4. EXPLAIN QUERY PLAN for has_recent_pr_event query uses
                # idx_episodes_kind_state_last_seen with no full table SCAN.
                plan_conn = sqlite3.connect(str(storm_db))
                try:
                    plan_rows = plan_conn.execute(
                        "EXPLAIN QUERY PLAN "
                        "SELECT DISTINCT source FROM episodes "
                        "WHERE kind = ? AND state = ? AND last_seen >= ?",
                        (sig_schema.KIND_PR_EVENT, sig_schema.STATE_FIRING, base_ts - 900.0),
                    ).fetchall()
                    plan_details = [str(row[3]) for row in plan_rows]
                finally:
                    plan_conn.close()
                _assert_no_full_table_scan(self, "has_recent_pr_event", plan_details)
                self.assertTrue(
                    any("idx_episodes_kind_state_last_seen" in line for line in plan_details),
                    f"expected idx_episodes_kind_state_last_seen in {plan_details!r}",
                )
            finally:
                controller.close()

            # 5. 500 resolved critical alerts across 10 sources (50 each) capped by
            # resolved_budget_per_hour=30 per source and fleet_resolved_budget_per_hour=120.
            res_db = tmp / "resolved_budget.db"
            res_cfg = sig_storm.StormConfig(
                budget_per_hour=0,
                per_cluster_budget_per_hour=0,
                fleet_budget_per_hour=0,
                resolved_budget_per_hour=30,
                fleet_resolved_budget_per_hour=120,
                prune_interval_seconds=60,
                prune_batch_limit=1_000,
            )
            res_ctrl = sig_storm.StormController(db_path=res_db, config=res_cfg)
            try:
                fired_500 = [
                    _make_signal(
                        source=f"src-{i // 50}",
                        kind="alert",
                        state=sig_schema.STATE_FIRING,
                        severity=sig_schema.SEVERITY_CRITICAL,
                        dedupe_id=f"indep-{i:03d}",
                        cluster=f"c-{i:03d}",
                        location="us-west1-a",
                        namespace="kube-system",
                        workload=f"wl-{i:03d}",
                        reason=f"DistinctCrit{i:03d}",
                    )
                    for i in range(500)
                ]
                for start in range(0, 500, 100):
                    res_ctrl.evaluate_batch(fired_500[start : start + 100], now=base_ts)

                resolved_500 = [
                    {**sig, "state": sig_schema.STATE_RESOLVED, "signal_id": f"r500-{i:03d}"}
                    for i, sig in enumerate(fired_500)
                ]
                resolved_by_source: Counter[str] = Counter()
                resolved_total = 0
                resolved_limited = 0
                for start in range(0, 500, 100):
                    chunk = resolved_500[start : start + 100]
                    for sig, dec in zip(chunk, res_ctrl.evaluate_batch(chunk, now=base_ts + 10.0)):
                        if dec.decision == sig_schema.DECISION_RESOLVED_UPDATE:
                            resolved_total += 1
                            resolved_by_source[sig["source"]] += 1
                        elif dec.decision == sig_schema.DECISION_RATE_LIMITED:
                            resolved_limited += 1
                self.assertEqual(resolved_total, 120)
                self.assertEqual(resolved_limited, 380)
                self.assertTrue(all(cnt <= 30 for cnt in resolved_by_source.values()))
                self.assertEqual(max(resolved_by_source.values()), 30)
            finally:
                res_ctrl.close()

            # 6. Stale never-resolved firing rows (10,000) pruned in bounded chunks of 1,000.
            prune_db = tmp / "prune.db"
            prune_cfg = sig_storm.StormConfig(
                budget_per_hour=0,
                per_cluster_budget_per_hour=0,
                fleet_budget_per_hour=0,
                stale_firing_retention_seconds=1_209_600,
                prune_interval_seconds=60,
                prune_batch_limit=1_000,
            )
            prune_ctrl = sig_storm.StormController(db_path=prune_db, config=prune_cfg)
            try:
                stale_ts = base_ts - 15 * 86_400
                seed_conn = sqlite3.connect(str(prune_db))
                try:
                    rows = [
                        (
                            f"alert/seed/stale-{i:05d}",
                            f"sig-stale-{i:05d}",
                            "seed",
                            "alert",
                            "alertmanager",
                            sig_schema.STATE_FIRING,
                            sig_schema.SEVERITY_WARNING,
                            f"c-{i}//",
                            "",
                            "stale",
                            stale_ts,
                            stale_ts,
                            None,
                            1,
                            0,
                            f"c-{i}",
                            "",
                            "[]",
                            0,
                            "",
                        )
                        for i in range(10_000)
                    ]
                    rows.extend(
                        (
                            f"alert/seed/fresh-{i:03d}",
                            f"sig-fresh-{i:03d}",
                            "seed",
                            "alert",
                            "alertmanager",
                            sig_schema.STATE_FIRING,
                            sig_schema.SEVERITY_WARNING,
                            f"f-{i}//",
                            "",
                            "fresh",
                            base_ts,
                            base_ts,
                            None,
                            1,
                            0,
                            f"f-{i}",
                            "",
                            "[]",
                            0,
                            "",
                        )
                        for i in range(100)
                    )
                    seed_conn.executemany(
                        "INSERT INTO episodes VALUES "
                        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        rows,
                    )
                    seed_conn.commit()
                finally:
                    seed_conn.close()

                def _count_stale() -> int:
                    conn = sqlite3.connect(str(prune_db))
                    try:
                        return int(
                            conn.execute(
                                "SELECT COUNT(*) FROM episodes WHERE episode_key LIKE 'alert/seed/stale-%'"
                            ).fetchone()[0]
                        )
                    finally:
                        conn.close()

                def _count_fresh() -> int:
                    conn = sqlite3.connect(str(prune_db))
                    try:
                        return int(
                            conn.execute(
                                "SELECT COUNT(*) FROM episodes WHERE episode_key LIKE 'alert/seed/fresh-%'"
                            ).fetchone()[0]
                        )
                    finally:
                        conn.close()

                tick_sig = _make_signal(
                    source="tick",
                    kind="alert",
                    state=sig_schema.STATE_INFO,
                    severity=sig_schema.SEVERITY_UNKNOWN,
                    dedupe_id="tick",
                    cluster="",
                    location="",
                    namespace="",
                    workload="",
                    reason="",
                )
                prune_ctrl.evaluate(tick_sig, now=base_ts + 120.0)
                after_first = _count_stale()
                self.assertEqual(after_first, 9_000)

                for step in range(2, 12):
                    prune_ctrl.evaluate(tick_sig, now=base_ts + step * 120.0)
                self.assertEqual(_count_stale(), 0)
                self.assertEqual(_count_fresh(), 100)
            finally:
                prune_ctrl.close()

            self.assertLess(t_burst, 30.0)
            _report(
                "signals_outage_50k",
                burst_50k_s=f"{t_burst:.3f}",
                rate_per_s=f"{50_000 / t_burst:.0f}",
                dispatched=decisions[sig_schema.DECISION_DISPATCH],
                folded=decisions[sig_schema.DECISION_FOLDED],
                deduped=decisions[sig_schema.DECISION_DEDUPED],
                noisy_dispatched=noisy_counts[sig_schema.DECISION_DISPATCH],
                resolved_emitted=resolved_total,
                resolved_limited=resolved_limited,
                stale_after_1_tick=after_first,
            )

    def test_ledger_100k_runs_and_rollups(self) -> None:
        scale = _scale_factor()
        num_runs = 100_000 * scale
        recent_runs = 80_000 * scale
        findings_per_run = 5
        capabilities = [f"cap-{i:02d}" for i in range(24)]
        now_dt = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        now_iso = now_dt.strftime(ledger_schema.UTC_ISO_FORMAT)

        # Precompute ISO timestamps (29 recent days + 180 historical days).
        recent_ts = [
            (now_dt - timedelta(days=(d % 28) + 1)).strftime(ledger_schema.UTC_ISO_FORMAT)
            for d in range(28)
        ]
        old_ts = [
            (now_dt - timedelta(days=120 + (d % 180))).strftime(ledger_schema.UTC_ISO_FORMAT)
            for d in range(180)
        ]

        with tempfile.TemporaryDirectory(prefix="scale-ledger-") as tmp_str:
            db_path = Path(tmp_str) / "outcome_ledger.db"

            t_seed_start = time.perf_counter()
            raw_conn = sqlite3.connect(str(db_path))
            try:
                raw_conn.execute("PRAGMA journal_mode=WAL")
                raw_conn.execute("PRAGMA synchronous=OFF")
                raw_conn.execute("PRAGMA temp_store=MEMORY")
                raw_conn.execute("PRAGMA foreign_keys=OFF")
                raw_conn.execute(ledger_store.CREATE_OUTCOME_RUNS_SQL)
                raw_conn.execute(ledger_store.CREATE_RUN_FINDINGS_SQL)

                chunk_size = 10_000
                run_batch: list[tuple[Any, ...]] = []
                finding_batch: list[tuple[Any, ...]] = []
                for idx in range(num_runs):
                    run_id = f"r-{idx:07d}"
                    cap = capabilities[idx % 24]
                    is_recent = idx < recent_runs
                    ts = recent_ts[idx % 28] if is_recent else old_ts[idx % 180]
                    is_responder = (idx % 10) == 0
                    status = "findings" if (idx % 2) == 0 else "verified"
                    pr_state = "closed" if (idx % 5) == 0 else ("merged" if (idx % 3) == 0 else "none")
                    edited = 1 if (pr_state == "merged" and (idx % 6) == 0) else 0
                    triage_s = float((idx % 300) + 1) if is_responder else None
                    cost = 0.05 if (idx % 4) == 0 else 0.0
                    run_batch.append(
                        (
                            run_id,
                            ts,
                            cap,
                            "responder" if is_responder else "auditor",
                            "rev-1",
                            "event" if is_responder else "schedule",
                            f"trg-{idx}",
                            status,
                            pr_state,
                            edited,
                            120,
                            triage_s,
                            1000 if cost > 0 else 0,
                            250 if cost > 0 else 0,
                            cost,
                            25.0,
                            10.0 if status == "verified" else 0.0,
                            findings_per_run,
                            findings_per_run if status == "verified" else 0,
                            1 if is_responder else 0,
                            "{}",
                            now_iso,
                        )
                    )
                    base_k = (idx % 40) * 1
                    for f_off in range(findings_per_run):
                        finding_batch.append(
                            (run_id, cap, ts, f"fk-{(base_k + f_off) % 50:02d}")
                        )
                    if len(run_batch) >= chunk_size:
                        raw_conn.executemany(
                            "INSERT INTO outcome_runs VALUES "
                            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            run_batch,
                        )
                        raw_conn.executemany(
                            ledger_store.INSERT_RUN_FINDING_SQL,
                            finding_batch,
                        )
                        run_batch.clear()
                        finding_batch.clear()
                if run_batch:
                    raw_conn.executemany(
                        "INSERT INTO outcome_runs VALUES "
                        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        run_batch,
                    )
                    raw_conn.executemany(
                        ledger_store.INSERT_RUN_FINDING_SQL,
                        finding_batch,
                    )
                raw_conn.commit()
            finally:
                raw_conn.close()

            store = ledger_store.OutcomeStore(db_path)
            try:
                # init_db creates indexes and backfills outcome_daily_rollups.
                store.init_db()
                t_seed = time.perf_counter() - t_seed_start

                # EXPLAIN QUERY PLAN: core queries use indexes (no full table scan).
                plans = store.explain_core_queries()
                for qname, details in plans.items():
                    _assert_no_full_table_scan(self, f"ledger.{qname}", details)

                # Measure summarize_outcomes(days=30) latency and tracemalloc peak.
                gc.collect()
                tracemalloc.start()
                try:
                    t0 = time.perf_counter()
                    summary_30 = ledger_aggregator.summarize_outcomes(
                        store, days=30, now=now_dt
                    )
                    t_sum30 = time.perf_counter() - t0
                    _, peak_bytes = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()

                self.assertEqual(summary_30["totals"]["runs_total"], recent_runs)
                self.assertLess(peak_bytes, 50 * 1024 * 1024)
                self.assertLess(t_sum30, 0.5 * max(1, scale))

                # Measure detect_refinements(days=30) latency, JSON size, and run_ids cap.
                t1 = time.perf_counter()
                refinements = ledger_refinement.detect_refinements(
                    store, days=30, now=now_dt
                )
                t_ref = time.perf_counter() - t1
                ref_bytes = len(
                    json.dumps(refinements, separators=(",", ":")).encode("utf-8")
                )
                self.assertTrue(refinements["proposals"])
                self.assertLess(ref_bytes, 256 * 1024)
                max_sample_ids = 0
                for prop in refinements["proposals"]:
                    for rep in prop["repeated_findings"]:
                        self.assertLessEqual(len(rep["run_ids"]), 10)
                        max_sample_ids = max(max_sample_ids, len(rep["run_ids"]))
                self.assertLess(t_ref, 1.0 * max(1, scale))

                # Prune old raw runs and confirm 365d/3650d rollup totals match.
                before_365 = ledger_aggregator.summarize_outcomes(
                    store, days=365, now=now_dt
                )["totals"]
                before_3650 = ledger_aggregator.summarize_outcomes(
                    store, days=3650, now=now_dt
                )["totals"]
                self.assertEqual(before_365["runs_total"], num_runs)
                self.assertEqual(before_3650["runs_total"], num_runs)

                t2 = time.perf_counter()
                prune_stats = store.prune_old_runs(
                    retention_days=90,
                    findings_retention_days=30,
                    batch_size=5_000,
                    now_iso=now_iso,
                )
                t_prune = time.perf_counter() - t2
                old_runs = num_runs - recent_runs
                self.assertEqual(prune_stats["runs_deleted"], old_runs)
                self.assertEqual(prune_stats["findings_deleted"], old_runs * findings_per_run)

                after_365 = ledger_aggregator.summarize_outcomes(
                    store, days=365, now=now_dt
                )["totals"]
                after_3650 = ledger_aggregator.summarize_outcomes(
                    store, days=3650, now=now_dt
                )["totals"]
                for key in (
                    "runs_total",
                    "findings_total",
                    "findings_fixed",
                    "incidents_triaged",
                    "incidents_avoided",
                    "prs_opened",
                    "prs_merged_unedited",
                    "prs_merged_edited",
                    "prs_closed",
                    "runs_with_cost",
                ):
                    self.assertEqual(after_365[key], before_365[key], f"365d {key}")
                    self.assertEqual(after_3650[key], before_3650[key], f"3650d {key}")
                for key in ("modeled_monthly_usd", "verified_monthly_usd", "llm_cost_usd"):
                    self.assertAlmostEqual(after_365[key], before_365[key], delta=1e-6)
                    self.assertAlmostEqual(after_3650[key], before_3650[key], delta=1e-6)
            finally:
                store.close()

            _report(
                "ledger_100k_rollups",
                scale_factor=scale,
                runs=num_runs,
                findings=num_runs * findings_per_run,
                seed_and_backfill_s=f"{t_seed:.3f}",
                summarize_30d_ms=f"{t_sum30 * 1000:.1f}",
                summarize_peak_mb=f"{peak_bytes / (1024 * 1024):.2f}",
                refinements_ms=f"{t_ref * 1000:.1f}",
                refinements_bytes=ref_bytes,
                max_run_ids=max_sample_ids,
                prune_s=f"{t_prune:.3f}",
            )

    def test_ledger_llm_cost_attribution_honesty(self) -> None:
        now_dt = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        now_iso = now_dt.strftime(ledger_schema.UTC_ISO_FORMAT)

        with tempfile.TemporaryDirectory(prefix="scale-cost-") as tmp_str:
            store = ledger_store.OutcomeStore(Path(tmp_str) / "ledger.db")
            try:
                store.init_db()
                t0 = time.perf_counter()
                for i in range(100):
                    store.record(
                        {
                            "schema": ledger_schema.OUTCOME_SCHEMA,
                            "run_id": f"cost-run-{i:03d}",
                            "timestamp": now_iso,
                            "capability": "working-set-rightsizing",
                            "capability_kind": "auditor",
                            "trigger_kind": "schedule",
                            "status": "verified",
                            "impact": {
                                "modeled_monthly_usd": 50.0,
                                "verified_monthly_usd": 20.0,
                                "findings_count": 2,
                                "findings_fixed": 2,
                            },
                        }
                    )

                s0 = ledger_aggregator.summarize_outcomes(store, days=30, now=now_dt)["totals"]
                self.assertEqual(s0["runs_total"], 100)
                self.assertEqual(s0["runs_with_cost"], 0)
                self.assertEqual(s0["llm_cost_source"], "unattributed")
                self.assertAlmostEqual(s0["cost_attribution_coverage"], 0.0, places=6)
                self.assertAlmostEqual(s0["llm_cost_usd"], 0.0, places=6)

                for i in range(10):
                    store.record(
                        {
                            "schema": ledger_schema.OUTCOME_SCHEMA,
                            "run_id": f"cost-run-{i:03d}",
                            "timestamp": now_iso,
                            "capability": "working-set-rightsizing",
                            "capability_kind": "auditor",
                            "trigger_kind": "schedule",
                            "status": "verified",
                            "token_usage": {
                                "input_tokens": 2000,
                                "output_tokens": 500,
                                "model": "gemini-2.5-pro",
                                "cost_usd": 0.12,
                            },
                        }
                    )

                s1 = ledger_aggregator.summarize_outcomes(store, days=30, now=now_dt)["totals"]
                self.assertEqual(s1["runs_with_cost"], 10)
                self.assertEqual(s1["llm_cost_source"], "partial")
                self.assertAlmostEqual(s1["cost_attribution_coverage"], 0.1, places=6)
                self.assertAlmostEqual(s1["llm_cost_usd"], 1.2, places=6)

                for i in range(10, 100):
                    store.record(
                        {
                            "schema": ledger_schema.OUTCOME_SCHEMA,
                            "run_id": f"cost-run-{i:03d}",
                            "timestamp": now_iso,
                            "capability": "working-set-rightsizing",
                            "capability_kind": "auditor",
                            "trigger_kind": "schedule",
                            "status": "verified",
                            "token_usage": {
                                "input_tokens": 2000,
                                "output_tokens": 500,
                                "model": "gemini-2.5-pro",
                                "cost_usd": 0.12,
                            },
                        }
                    )

                s2 = ledger_aggregator.summarize_outcomes(store, days=30, now=now_dt)["totals"]
                s2_rollup = ledger_aggregator.summarize_outcomes(store, days=365, now=now_dt)["totals"]
                elapsed = time.perf_counter() - t0
                for totals in (s2, s2_rollup):
                    self.assertEqual(totals["runs_with_cost"], 100)
                    self.assertEqual(totals["llm_cost_source"], "attributed")
                    self.assertAlmostEqual(totals["cost_attribution_coverage"], 1.0, places=6)
                    self.assertAlmostEqual(totals["llm_cost_usd"], 12.0, places=6)
            finally:
                store.close()

            _report(
                "ledger_llm_cost_honesty",
                elapsed_s=f"{elapsed:.3f}",
                states="unattributed->partial(0.1,$1.20)->attributed(1.0,$12.00)",
            )

    def test_capabilities_wave_planner_and_trigger_selectivity(self) -> None:
        cap_dir = PLATFORM_DIR / "capabilities"
        packs = runtime_bridge.get_capability_packs(cap_dir)
        self.assertEqual(len(packs), 24)

        # Bare warning alert matches only incident-triage-and-timeline (not 14).
        bare_warning = {
            "kind": "alert",
            "state": "firing",
            "severity": "warning",
            "reason": "GenericHighCPU",
        }
        raw_alert_matches = [m["name"] for m in cap_runner.match_event(bare_warning, packs)]
        bridge_alert_matches = [
            p["name"]
            for p in runtime_bridge.match_packs_for_signal(bare_warning, builtin_dir=cap_dir)
        ]
        self.assertEqual(raw_alert_matches, ["incident-triage-and-timeline"])
        self.assertEqual(bridge_alert_matches, ["incident-triage-and-timeline"])

        # 1-line Deployment PR matches <= 3 packs (not 13).
        pr_files = ["apps/checkout/deployment.yaml"]
        raw_pr_matches = sorted(
            name for name, pack in packs.items() if cap_runner.pr_trigger_matches(pack, pr_files)
        )
        bridge_pr_matches = [
            p["name"]
            for p in runtime_bridge.match_packs_for_signal(
                {
                    "kind": "pr-event",
                    "state": "firing",
                    "labels": {"changed_files": pr_files},
                },
                builtin_dir=cap_dir,
            )
        ]
        self.assertLessEqual(len(raw_pr_matches), 3, raw_pr_matches)
        self.assertIn("iac-pr-risk-gate", raw_pr_matches)
        self.assertLessEqual(len(bridge_pr_matches), 3, bridge_pr_matches)

        # plan_waves across 1,000 drifted clusters in 50 repos.
        targets = [
            {
                "cluster": f"c-{i:04d}",
                "repo": f"org/repo-{i % 50:02d}",
                "region": f"us-central{(i % 2) + 1}",
                "env": "canary" if i == 999 else "prod",
            }
            for i in range(1_000)
        ]
        t0 = time.perf_counter()
        plan = cap_runner.plan_waves(
            targets,
            group_by="repo",
            waves=(1, 10, 50, 200),
            max_clusters_per_pr=10,
            max_prs_per_run=3,
        )
        t_plan = time.perf_counter() - t0

        self.assertEqual(plan["total_targets"], 1_000)
        self.assertEqual(plan["waves"][0]["target_count"], 1)
        self.assertTrue(plan["waves"][0]["is_canary"])
        self.assertEqual(plan["waves"][0]["batches"][0]["clusters"], ["c-0999"])
        self.assertLessEqual(len(plan["selected_batches"]), 3)

        seen_clusters: list[str] = []
        for wave in plan["waves"]:
            for batch in wave["batches"]:
                self.assertGreaterEqual(len(batch["clusters"]), 1)
                self.assertLessEqual(len(batch["clusters"]), 10)
                seen_clusters.extend(batch["clusters"])
        self.assertEqual(len(seen_clusters), 1_000)
        self.assertEqual(len(set(seen_clusters)), 1_000)
        self.assertEqual(set(seen_clusters), {t["cluster"] for t in targets})

        # Confirm max_prs_per_run=3 caps selected_batches when wave 0 spans >3 batches.
        plan_wide = cap_runner.plan_waves(
            targets,
            group_by="repo",
            waves=(100,),
            max_clusters_per_pr=10,
            max_prs_per_run=3,
        )
        self.assertEqual(len(plan_wide["selected_batches"]), 3)
        self.assertLess(t_plan, 2.0)
        _report(
            "capabilities_waves_and_triggers",
            packs=len(packs),
            bare_warning_matches=len(raw_alert_matches),
            deployment_pr_matches=len(raw_pr_matches),
            waves=plan["wave_count"],
            batches=plan["batch_count"],
            plan_ms=f"{t_plan * 1000:.2f}",
        )

    def test_verify_render_monorepo_500_files_and_shared_base(self) -> None:
        with tempfile.TemporaryDirectory(prefix="scale-verify-") as tmp_str:
            repo = Path(tmp_str) / "monorepo"
            repo.mkdir()
            _run_git(repo, "init", "-q", "-b", "main")

            # > 20 MiB total across filler blobs so full `git archive` would exceed 16 MiB.
            blobs_dir = repo / "blobs"
            blobs_dir.mkdir()
            blob_bytes = b"0123456789abcdef" * 1_152  # 18 KiB each
            total_written = 0
            for i in range(1_200):
                p = blobs_dir / f"b-{i:04d}.txt"
                p.write_bytes(blob_bytes)
                total_written += len(blob_bytes)
            self.assertGreater(total_written, 20 * 1024 * 1024)

            # Shared Kustomize base + 100 overlays.
            base_dir = repo / "base"
            base_dir.mkdir()
            (base_dir / "kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "- configmap.yaml\n",
                encoding="utf-8",
            )
            base_cm = base_dir / "configmap.yaml"
            base_cm.write_text(
                "apiVersion: v1\nkind: ConfigMap\n"
                "metadata:\n  name: shared\n  namespace: default\n"
                "data:\n  key: v1\n",
                encoding="utf-8",
            )
            for i in range(100):
                ov = repo / "overlays" / f"o-{i:03d}"
                ov.mkdir(parents=True)
                (ov / "kustomization.yaml").write_text(
                    "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                    "kind: Kustomization\n"
                    "resources:\n"
                    "- ../../base\n",
                    encoding="utf-8",
                )

            # 1 standalone plain YAML file.
            app_yaml = repo / "apps" / "demo" / "configmap.yaml"
            app_yaml.parent.mkdir(parents=True)
            app_yaml.write_text(
                "apiVersion: v1\nkind: ConfigMap\n"
                "metadata:\n  name: demo\n  namespace: default\n"
                "data:\n  key: v1\n",
                encoding="utf-8",
            )

            # 500 Terraform files.
            tf_paths: list[Path] = []
            for i in range(500):
                tf_p = repo / "infra" / f"c-{i:03d}" / "main.tf"
                tf_p.parent.mkdir(parents=True)
                tf_p.write_text(
                    f'resource "google_container_cluster" "c" {{\n'
                    f'  name        = "cluster-{i:03d}"\n'
                    f'  location    = "us-central1"\n'
                    f'  description = "v1"\n'
                    f"}}\n",
                    encoding="utf-8",
                )
                tf_paths.append(tf_p)

            _run_git(repo, "add", ".")
            _run_git(repo, "commit", "-q", "-m", "initial monorepo")
            base_sha = _run_git(repo, "rev-parse", "HEAD")

            # A. 1-file YAML edit succeeds without hitting 16 MiB git archive cap.
            app_yaml.write_text(
                "apiVersion: v1\nkind: ConfigMap\n"
                "metadata:\n  name: demo\n  namespace: default\n"
                "data:\n  key: v2\n",
                encoding="utf-8",
            )
            t0 = time.perf_counter()
            res_yaml = verify_render.render_changes(repo_dir=repo, base_ref=base_sha)
            t_yaml = time.perf_counter() - t0
            self.assertEqual(res_yaml["errors"], [])
            self.assertFalse(res_yaml["has_unknown"])
            self.assertEqual(res_yaml["changed_files"], ["apps/demo/configmap.yaml"])
            self.assertLess(t_yaml, 5.0)
            _run_git(repo, "checkout", "--", "apps/demo/configmap.yaml")

            # B. 500-file .tf edit with synthetic ~20 MB provider schema parses schema once.
            pad_desc = "x" * 2_000
            resource_schemas: dict[str, Any] = {
                "google_container_cluster": {
                    "block": {
                        "attributes": {
                            "description": {"type": "string", "force_new": False},
                            "network": {"type": "string", "force_new": True},
                        }
                    }
                }
            }
            for r_idx in range(500):
                resource_schemas[f"google_synthetic_{r_idx:03d}"] = {
                    "block": {
                        "attributes": {
                            f"attr_{a:02d}": {
                                "type": "string",
                                "force_new": (a == 0),
                                "description": pad_desc,
                            }
                            for a in range(20)
                        }
                    }
                }
            provider_schema = {
                "provider_schemas": {
                    "registry.terraform.io/hashicorp/google": {
                        "resource_schemas": resource_schemas
                    }
                }
            }

            for i, tf_p in enumerate(tf_paths):
                tf_p.write_text(
                    f'resource "google_container_cluster" "c" {{\n'
                    f'  name        = "cluster-{i:03d}"\n'
                    f'  location    = "us-central1"\n'
                    f'  description = "v2"\n'
                    f"}}\n",
                    encoding="utf-8",
                )

            with mock.patch.object(
                verify_render,
                "parse_provider_schema_force_new",
                wraps=verify_render.parse_provider_schema_force_new,
            ) as schema_spy:
                t1 = time.perf_counter()
                res_tf = verify_render.render_changes(
                    repo_dir=repo,
                    base_ref=base_sha,
                    provider_schema=provider_schema,
                    max_changed_files=1_000,
                )
                t_tf = time.perf_counter() - t1
            self.assertEqual(schema_spy.call_count, 1)
            self.assertEqual(res_tf["errors"], [])
            self.assertFalse(res_tf["has_unknown"])
            self.assertEqual(len(res_tf["changed_files"]), 500)
            self.assertLess(t_tf, 10.0)
            _run_git(repo, "checkout", "--", "infra")

            # C. Shared base/ edit hitting 100 overlays fails closed cleanly at max_render_targets=25.
            base_cm.write_text(
                "apiVersion: v1\nkind: ConfigMap\n"
                "metadata:\n  name: shared\n  namespace: default\n"
                "data:\n  key: v2\n",
                encoding="utf-8",
            )
            t2 = time.perf_counter()
            res_base = verify_render.render_changes(
                repo_dir=repo, base_ref=base_sha, max_render_targets=25
            )
            t_base = time.perf_counter() - t2
            self.assertTrue(res_base["has_unknown"])
            err_joined = "\n".join(res_base["errors"])
            self.assertIn("max_render_targets=25", err_joined)
            self.assertTrue("100" in err_joined or "101" in err_joined, err_joined)
            self.assertLess(t_base, 5.0)

        # D. format_preflight_markdown with 5,000 failures stays <= 60,000 chars.
        assertions = tuple(
            verify_contract.AssertionResult(
                name=f"check_{i:04d}",
                status=verify_contract.VERDICT_FAIL,
                detail=f"violation {i:04d} detail payload " + ("z" * 40),
            )
            for i in range(5_000)
        )
        verify_result = verify_contract.VerifyResult(
            mode=verify_contract.MODE_PREFLIGHT,
            verdict=verify_contract.VERDICT_FAIL,
            risk=verify_contract.RiskSummary(
                level=verify_contract.RISK_HIGH,
                supported=True,
                disruption=verify_contract.DISRUPTION_IN_PLACE,
            ),
            rendered_formats=("yaml",),
            assertions=assertions,
            blockers=tuple(f"blocker {i}" for i in range(200)),
        )
        md = verify_gate.format_preflight_markdown(verify_result)
        self.assertLessEqual(len(md), 60_000)
        self.assertIn("truncated", md.lower())

        # E. pdb_allows_disruption with 1,000 PDBs x 1,000 Deployments runs in < 2s
        # and does not cross-match clusters sharing the same namespace.
        objects: list[dict[str, Any]] = []
        for i in range(1_000):
            root = f"clusters/c-{i:04d}"
            objects.append(
                {
                    "apiVersion": "policy/v1",
                    "kind": "PodDisruptionBudget",
                    "metadata": {"name": f"web-pdb-{i:04d}", "namespace": "default"},
                    "spec": {"minAvailable": 1, "selector": {"matchLabels": {"app": "web"}}},
                    "_source_root": root,
                }
            )
            objects.append(
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": {"name": f"web-{i:04d}", "namespace": "default"},
                    "spec": {
                        "replicas": 3,
                        "template": {"metadata": {"labels": {"app": "web"}}},
                    },
                    "_source_root": root,
                }
            )
        t3 = time.perf_counter()
        pdb_res = verify_invariants.evaluate_all(
            [{"type": "pdb_allows_disruption"}], {"objects_after": objects}
        )
        t_pdb = time.perf_counter() - t3
        self.assertEqual(len(pdb_res), 1)
        self.assertEqual(pdb_res[0].status, verify_contract.VERDICT_PASS)
        self.assertLess(t_pdb, 2.0)

        # Cross-cluster isolation: PDB in cluster-a must NOT match Deployment in cluster-b.
        iso_objects = [
            {
                "apiVersion": "policy/v1",
                "kind": "PodDisruptionBudget",
                "metadata": {"name": "api-pdb", "namespace": "default"},
                "spec": {"minAvailable": 2, "selector": {"matchLabels": {"app": "api"}}},
                "_source_root": "clusters/cluster-a",
            },
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "api", "namespace": "default"},
                "spec": {
                    "replicas": 5,
                    "template": {"metadata": {"labels": {"app": "api"}}},
                },
                "_source_root": "clusters/cluster-b",
            },
        ]
        iso_res = verify_invariants.evaluate_all(
            [{"type": "pdb_allows_disruption"}], {"objects_after": iso_objects}
        )
        self.assertEqual(iso_res[0].status, verify_contract.VERDICT_UNKNOWN)
        self.assertIn("no matching workload replicas", iso_res[0].detail)

        _report(
            "verify_render_monorepo",
            repo_mib=f"{total_written / (1024 * 1024):.1f}",
            yaml_1file_s=f"{t_yaml:.3f}",
            tf_500files_s=f"{t_tf:.3f}",
            schema_parse_calls=schema_spy.call_count,
            shared_base_100ov_s=f"{t_base:.3f}",
            md_5k_chars=len(md),
            pdb_1kx1k_ms=f"{t_pdb * 1000:.1f}",
        )

    def test_verify_killswitch_800_repos_500_prs(self) -> None:
        repos = [f"org/repo-{i:03d}" for i in range(800)]
        reserved_label = automerge_eligibility.RESERVED_LABELS[-1]

        repo0_prs: list[dict[str, Any]] = []
        agent_revs: set[str] = set()
        human_revs: set[str] = set()
        for num in range(1, 501):
            rev = f"{num:040x}"
            if num <= 50:
                agent_revs.add(rev)
                repo0_prs.append(
                    {
                        "number": num,
                        "source": f"platform-agent/fix-{num:03d}",
                        "author": "kube-agents[bot]",
                        "labels": [reserved_label],
                        "sourceRevision": rev,
                    }
                )
            else:
                human_revs.add(rev)
                repo0_prs.append(
                    {
                        "number": num,
                        "source": f"feat/human-{num:03d}",
                        "author": "alice",
                        "labels": [],
                        "sourceRevision": rev,
                    }
                )

        injected_429_page2 = False
        injected_429_status = False
        abort_after_500 = True
        list_calls: Counter[str] = Counter()
        status_get_revs: list[str] = []
        status_set_revs: list[str] = []
        label_removed_nums: list[int] = []
        sleep_calls: list[float] = []

        class FakeForge:
            name = "github"
            labels = True
            commit_statuses = True
            text_sets_labels = False

            def proposal_list(
                self, _api: Any, repo: str, req: dict[str, Any]
            ) -> dict[str, Any]:
                nonlocal injected_429_page2
                list_calls[repo] += 1
                if abort_after_500 and int(repo.rsplit("-", 1)[1]) >= 500:
                    raise RuntimeError("simulated mid-run abort")
                if repo != "org/repo-000":
                    return {"proposals": [], "truncated": False}
                page = int(req.get("page") or 1)
                limit = int(req.get("limit") or 100)
                if page == 2 and not injected_429_page2:
                    injected_429_page2 = True
                    raise verify_killswitch.KillSwitchError(
                        "HTTP 429 rate limited", status=429, retry_after=0.001
                    )
                start = (page - 1) * limit
                end = start + limit
                return {
                    "proposals": repo0_prs[start:end],
                    "truncated": end < len(repo0_prs),
                }

            def proposal_update(
                self, _api: Any, _repo: str, req: dict[str, Any]
            ) -> dict[str, Any]:
                label_removed_nums.append(int(req["number"]))
                return {"ok": True}

            def commit_status_get(
                self, _api: Any, _repo: str, req: dict[str, Any]
            ) -> dict[str, Any]:
                nonlocal injected_429_status
                rev = str(req["revision"])
                if rev == f"{1:040x}" and not injected_429_status:
                    injected_429_status = True
                    raise verify_killswitch.KillSwitchError(
                        "HTTP 429 secondary rate limit", status=429, retry_after=0.001
                    )
                status_get_revs.append(rev)
                return {"status": {"state": vcs_broker.STATUS_SUCCESS}}

            def commit_status_set(
                self, _api: Any, _repo: str, req: dict[str, Any]
            ) -> dict[str, Any]:
                status_set_revs.append(str(req["revision"]))
                return {"ok": True}

        real_clear = vcs_broker.clear_automerge_marks_for_forge

        def wrapped_clear(*args: Any, **kwargs: Any) -> dict[str, Any]:
            kwargs["sleep"] = sleep_calls.append
            return real_clear(*args, **kwargs)

        fake_forge = FakeForge()
        with tempfile.TemporaryDirectory(prefix="scale-ks-") as tmp_str:
            tmp = Path(tmp_str)
            cursor_file = tmp / "cursor.json"
            state_file = tmp / "autonomy.json"

            with (
                mock.patch.dict(os.environ, {"KUBEAGENTS_AUTONOMY_ADMINS": "operator"}, clear=False),
                mock.patch.object(
                    vcs_broker, "clear_automerge_marks_for_forge", side_effect=wrapped_clear
                ),
                mock.patch.object(
                    verify_killswitch.autonomy,
                    "pause",
                    wraps=verify_killswitch.autonomy.pause,
                ) as pause_spy,
            ):
                os.environ.pop("CREDENTIAL_PROXY_URL", None)
                t0 = time.perf_counter()
                res1 = verify_killswitch.run_killswitch(
                    repos=repos,
                    forge_adapter=fake_forge,
                    api=lambda *_a, **_kw: {},
                    execute=True,
                    state_file=state_file,
                    state_cursor=cursor_file,
                    max_workers=1,
                    max_mutations_per_minute=0,
                    via_broker=False,
                )
                t_run1 = time.perf_counter() - t0

                pause_spy.assert_called_once()
                self.assertIs(pause_spy.call_args.kwargs.get("notify_broker"), True)
                self.assertEqual(res1["results"]["org/repo-000"]["proposals_scanned"], 500)
                # 5 pages + 1 injected 429 retry on page 2.
                self.assertEqual(list_calls["org/repo-000"], 6)
                self.assertEqual(set(status_get_revs), agent_revs)
                self.assertEqual(len(status_get_revs), 50)
                self.assertFalse(set(status_get_revs) & human_revs)
                self.assertEqual(len(label_removed_nums), 50)
                self.assertEqual(len(status_set_revs), 50)
                self.assertGreaterEqual(len(sleep_calls), 2)
                self.assertEqual(len(res1["errors"]), 300)

                cursor_data = json.loads(cursor_file.read_text(encoding="utf-8"))
                self.assertEqual(len(cursor_data["completed"]), 500)

                # Resume from cursor after simulated abort: only repos 500..799 execute.
                abort_after_500 = False
                list_calls.clear()
                t1 = time.perf_counter()
                res2 = verify_killswitch.run_killswitch(
                    repos=repos,
                    forge_adapter=fake_forge,
                    api=lambda *_a, **_kw: {},
                    execute=True,
                    state_file=state_file,
                    state_cursor=cursor_file,
                    max_workers=1,
                    max_mutations_per_minute=0,
                    via_broker=False,
                )
                t_run2 = time.perf_counter() - t1

                self.assertEqual(res2["repos_skipped"], 500)
                self.assertEqual(res2["repos_processed"], 300)
                self.assertEqual(res2["errors"], [])
                self.assertEqual(len(list_calls), 300)
                self.assertEqual(set(list_calls), set(repos[500:]))

            _report(
                "verify_killswitch_800",
                run1_s=f"{t_run1:.3f}",
                run2_s=f"{t_run2:.3f}",
                repo0_prs_scanned=500,
                status_get_calls=len(status_get_revs),
                retries_429=len(sleep_calls),
                resumed_skipped=res2["repos_skipped"],
                resumed_processed=res2["repos_processed"],
            )

    def test_sweep_pr_risk_gate_800_repos_2000_prs(self) -> None:
        import gitops_workspace

        self.assertEqual(gsg.PR_RISK_GATE_DEFAULT_MAX_PER_TICK, 10)
        self.assertEqual(forge_budget.JOBS.get("pr-risk-gate"), forge_budget.JOBS[gsg.PR_RISK_GATE_JOB])
        self.assertGreater(forge_budget.JOBS["pr-risk-gate"], 1)

        repos = [f"org/repo-{i:03d}" for i in range(800)]

        # 2,000 open non-agent PRs: 2 on repos 0..399, 3 on repos 400..799.
        listing_repos: list[dict[str, Any]] = []
        pr_counter = 0
        for i, repo in enumerate(repos):
            count = 2 if i < 400 else 3
            ext: list[dict[str, Any]] = []
            for j in range(1, count + 1):
                pr_counter += 1
                ext.append(
                    {
                        "number": j,
                        "source": f"feat/pr-{pr_counter}",
                        "sourceRevision": f"{pr_counter:040x}",
                        "author": "alice",
                        "labels": [],
                        "updated": "2026-12-22T12:00:00Z",
                        "url": f"https://github.com/{repo}/pull/{j}",
                    }
                )
            listing_repos.append(
                {
                    "repository": repo,
                    "state": "listed",
                    "login": "kube-agents[bot]",
                    "proposals": [],
                    "externalProposals": ext,
                    "externalTruncated": False,
                }
            )
        self.assertEqual(pr_counter, 2_000)

        class FakeProvider:
            def __init__(self) -> None:
                self.current_job = ""
                self.observed_jobs: set[str] = set()
                self.viewer_calls = 0
                self.list_open_calls: list[str] = []
                self.list_comment_calls: list[tuple[str, int]] = []
                self.rate_limit_repo = ""
                self.open_prs_by_repo: dict[str, list[forge.PullRequest]] = {}

            @contextlib.contextmanager
            def using_job(self, job: str):
                prev = self.current_job
                self.current_job = job
                try:
                    yield
                finally:
                    self.current_job = prev

            def truncations(self) -> list[Any]:
                return []

            def viewer_login(self, _repo: str) -> str:
                self.observed_jobs.add(self.current_job)
                self.viewer_calls += 1
                return "kube-agents[bot]"

            def list_open_prs(self, repo: str) -> list[forge.PullRequest]:
                self.observed_jobs.add(self.current_job)
                self.list_open_calls.append(repo)
                if self.rate_limit_repo and repo == self.rate_limit_repo:
                    raise forge.ForgeError(
                        "FORGE_RATE_LIMITED",
                        "quota exhausted",
                        retry_at=int(time.time()) + 120,
                        held_by="broker",
                    )
                return list(self.open_prs_by_repo.get(repo, ()))

            def list_comments(self, repo: str, pr: forge.PullRequest) -> list[forge.Comment]:
                self.observed_jobs.add(self.current_job)
                self.list_comment_calls.append((repo, pr.number))
                return []

        with tempfile.TemporaryDirectory(prefix="scale-sweep-") as tmp_str:
            tmp = Path(tmp_str)

            # A. Shared-listing tick: 0 list_open_prs, 0 viewer_login, job == "pr-risk-gate",
            # and 2nd tick makes 0 list_comments calls (no alphabetical eviction at 2,000 PRs).
            home_a = tmp / "home_a"
            provider_a = FakeProvider()
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "HERMES_HOME": str(home_a),
                        "PR_RISK_GATE_ENABLED": "true",
                        "PR_RISK_GATE_MAX_PER_TICK": "2500",
                    },
                    clear=False,
                ),
                mock.patch.object(gitops_workspace, "get_managed_repos", return_value=repos),
                mock.patch.object(
                    gsg.forge,
                    "call_install",
                    return_value={"repositories": listing_repos},
                ) as listing_spy,
            ):
                os.environ.pop("SESSION_KV_DB_PATH", None)
                t0 = time.perf_counter()
                res1 = gsg.sweep_pr_risk_gate(provider=provider_a)
                self.assertEqual(len(res1.cards), 2_000)
                if res1.settle is not None:
                    res1.settle(True)
                t_tick1 = time.perf_counter() - t0

                self.assertEqual(listing_spy.call_count, 1)
                self.assertEqual(len(provider_a.list_open_calls), 0)
                self.assertEqual(provider_a.viewer_calls, 0)
                self.assertEqual(len(provider_a.list_comment_calls), 2_000)
                self.assertEqual(provider_a.observed_jobs, {"pr-risk-gate"})

                seen_path = home_a / gsg.PR_RISK_GATE_RECORD
                self.assertEqual(len(json.loads(seen_path.read_text(encoding="utf-8"))), 2_000)

                provider_a.list_comment_calls.clear()
                t1 = time.perf_counter()
                res2 = gsg.sweep_pr_risk_gate(provider=provider_a)
                t_tick2 = time.perf_counter() - t1
                self.assertEqual(len(res2.cards), 0)
                self.assertEqual(len(provider_a.list_open_calls), 0)
                self.assertEqual(provider_a.viewer_calls, 0)
                self.assertEqual(len(provider_a.list_comment_calls), 0)

            # B. FORGE_RATE_LIMITED stops that quota immediately and saves cursor.
            home_b = tmp / "home_b"
            rl_repos = [f"org-a/repo-{i:03d}" for i in range(100)] + [
                f"org-b/repo-{i:03d}" for i in range(100)
            ]
            provider_b = FakeProvider()
            provider_b.rate_limit_repo = "org-a/repo-002"
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "HERMES_HOME": str(home_b),
                        "PR_RISK_GATE_ENABLED": "true",
                        "PR_RISK_GATE_MAX_PER_TICK": "10",
                    },
                    clear=False,
                ),
                mock.patch.object(gitops_workspace, "get_managed_repos", return_value=rl_repos),
                mock.patch.object(
                    gsg.forge,
                    "call_install",
                    side_effect=forge.ForgeError("PROPOSAL_LISTING_UNAVAILABLE", "off"),
                ),
            ):
                os.environ.pop("SESSION_KV_DB_PATH", None)
                gsg.sweep_pr_risk_gate(provider=provider_b)

            org_a_calls = [r for r in provider_b.list_open_calls if r.startswith("org-a/")]
            org_b_calls = [r for r in provider_b.list_open_calls if r.startswith("org-b/")]
            self.assertEqual(org_a_calls, ["org-a/repo-000", "org-a/repo-001", "org-a/repo-002"])
            self.assertEqual(len(org_b_calls), 100)
            self.assertEqual(provider_b.observed_jobs, {"pr-risk-gate"})
            saved_state = json.loads((home_b / gsg.PR_RISK_GATE_STATE).read_text(encoding="utf-8"))
            self.assertEqual(
                saved_state["cursors"].get(gsg._pr_quota_key("org-a/repo-000")),
                "org-a/repo-001",
            )

            # C. max_per_tick=10 advances cursor fairly across all 800 repos without starvation.
            home_c = tmp / "home_c"
            one_pr_listing = [
                {
                    "repository": repo,
                    "state": "listed",
                    "login": "kube-agents[bot]",
                    "proposals": [],
                    "externalProposals": [
                        {
                            "number": 1,
                            "source": f"feat/r-{i:03d}",
                            "sourceRevision": f"{(i + 1):040x}",
                            "author": "alice",
                            "labels": [],
                            "updated": "2026-12-22T12:00:00Z",
                            "url": f"https://github.com/{repo}/pull/1",
                        }
                    ],
                    "externalTruncated": False,
                }
                for i, repo in enumerate(repos)
            ]
            provider_c = FakeProvider()
            visited_repos: set[str] = set()
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "HERMES_HOME": str(home_c),
                        "PR_RISK_GATE_ENABLED": "true",
                        "PR_RISK_GATE_MAX_PER_TICK": "10",
                    },
                    clear=False,
                ),
                mock.patch.object(gitops_workspace, "get_managed_repos", return_value=repos),
                mock.patch.object(
                    gsg.forge,
                    "call_install",
                    return_value={"repositories": one_pr_listing},
                ),
            ):
                os.environ.pop("SESSION_KV_DB_PATH", None)
                t2 = time.perf_counter()
                for _tick in range(80):
                    res_t = gsg.sweep_pr_risk_gate(provider=provider_c)
                    self.assertEqual(len(res_t.cards), 10)
                    for r_name, _num in provider_c.list_comment_calls:
                        visited_repos.add(r_name)
                    provider_c.list_comment_calls.clear()
                    # Even without settling cards as seen, cursor must advance to all 800 repos.
                t_fair = time.perf_counter() - t2
            self.assertEqual(len(visited_repos), 800)
            self.assertEqual(visited_repos, set(repos))

            # D. In-flight push review skips list_comments.
            home_d = tmp / "home_d"
            home_d.mkdir(parents=True)
            session_kv_db = home_d / "session_kv.db"
            signals_db = home_d / runtime_bridge.SIGNALS_DB_FILENAME
            sha_inflight = "a" * 40
            sha_fresh = "b" * 40
            ctrl = sig_storm.StormController(db_path=signals_db)
            try:
                pr_sig = _make_signal(
                    source="github",
                    kind=sig_schema.KIND_PR_EVENT,
                    state=sig_schema.STATE_FIRING,
                    severity=sig_schema.SEVERITY_WARNING,
                    dedupe_id=f"org/repo-000#1@{sha_inflight}",
                    cluster="",
                    location="",
                    namespace="",
                    workload="feat/inflight",
                    reason="pr_opened",
                )
                dec = ctrl.evaluate(pr_sig)
                self.assertEqual(dec.decision, sig_schema.DECISION_DISPATCH)
            finally:
                ctrl.close()

            provider_d = FakeProvider()
            provider_d.open_prs_by_repo["org/repo-000"] = [
                forge.PullRequest(
                    number=1,
                    head_ref="feat/inflight",
                    author="alice",
                    head_sha=sha_inflight,
                    url="https://github.com/org/repo-000/pull/1",
                ),
                forge.PullRequest(
                    number=2,
                    head_ref="feat/fresh",
                    author="alice",
                    head_sha=sha_fresh,
                    url="https://github.com/org/repo-000/pull/2",
                ),
            ]
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "HERMES_HOME": str(home_d),
                        "SESSION_KV_DB_PATH": str(session_kv_db),
                        "PR_RISK_GATE_ENABLED": "true",
                        "PR_RISK_GATE_MAX_PER_TICK": "10",
                    },
                    clear=False,
                ),
                mock.patch.object(
                    gitops_workspace, "get_managed_repos", return_value=["org/repo-000"]
                ),
            ):
                os.environ.pop("AGENTIC_SHARED_DB", None)
                res_d = gsg.sweep_pr_risk_gate(provider=provider_d)

            self.assertEqual(provider_d.list_comment_calls, [("org/repo-000", 2)])
            self.assertEqual(len(res_d.cards), 1)
            self.assertEqual(provider_d.observed_jobs, {"pr-risk-gate"})

            _report(
                "sweep_pr_risk_gate_800",
                tick1_2k_s=f"{t_tick1:.3f}",
                tick2_cached_s=f"{t_tick2:.3f}",
                fair_80ticks_s=f"{t_fair:.3f}",
                org_a_stopped_at=len(org_a_calls),
                org_b_scanned=len(org_b_calls),
            )

    def test_scheduled_outcome_receipt_handoff(self) -> None:
        # Both the profile roster and the operator's migrated jobs load these
        # skills. Check the actual scheduled prompts, not just the guide on disk.
        packs = runtime_bridge.get_capability_packs(PLATFORM_DIR / "capabilities")
        jobs = json.loads((PLATFORM_DIR / "cron/jobs.json").read_text())["jobs"]
        by_id = {job["id"]: job for job in jobs}
        for name in NEW_CRON_JOB_IDS:
            with self.subTest(job=name):
                job = by_id[name]
                self.assertIn("record_outcome", job["prompt"])
                self.assertIn("human-friendly-output.md", job["prompt"])
                plan = cap_runner.plan_run(packs[name], "schedule", skills_dir=PLATFORM_DIR / "skills",
                                           require_skill=True, include_a2a_prompt=True)
                self.assertEqual(plan["a2a_submit"]["skills"], job["skills"])
                self.assertTrue(plan["assets"]["output_standard_loaded"])
                skill = Path(plan["assets"]["skill_path"]).read_text()
                self.assertIn("`receipt_bundles`", skill)
                prompt = plan["a2a_submit"]["prompt"]
                self.assertIn("`receipt_bundle`", prompt)
                self.assertIn("`receipt_summary.sha256`", prompt)
                self.assertIn("unsupported", prompt.lower())

    def test_cron_schedule_spread(self) -> None:
        jobs_path = PLATFORM_DIR / "cron" / "jobs.json"
        builtin_path = REPO_ROOT / "k8s-operator" / "internal" / "cronmigrate" / "builtin_jobs.json"

        jobs_list = json.loads(jobs_path.read_text(encoding="utf-8"))["jobs"]
        builtin_list = json.loads(builtin_path.read_text(encoding="utf-8"))
        jobs_by_id = {entry["id"]: entry for entry in jobs_list}
        builtin_by_id = {entry["id"]: entry for entry in builtin_list}

        self.assertEqual(len(NEW_CRON_JOB_IDS), 15)
        new_id_set = set(NEW_CRON_JOB_IDS)
        packs = runtime_bridge.get_capability_packs(PLATFORM_DIR / "capabilities")

        wave_pr_checked = 0
        rollup_checked = 0
        for job_id in NEW_CRON_JOB_IDS:
            self.assertIn(job_id, jobs_by_id, f"{job_id} missing from jobs.json")
            self.assertIn(job_id, builtin_by_id, f"{job_id} missing from builtin_jobs.json")
            job = jobs_by_id[job_id]
            builtin = builtin_by_id[job_id]
            self.assertTrue(job.get("enabled", True), f"{job_id} must be enabled")
            self.assertFalse(job.get("no_agent", False), f"{job_id} must be an LLM job")
            self.assertEqual(builtin["prompt"], job["prompt"], f"{job_id} prompt drift")
            self.assertEqual(builtin["skills"], job["skills"], f"{job_id} skills drift")

            prompt = str(job["prompt"])
            prompt_low = prompt.lower()
            self.assertIn("human-friendly-output.md", prompt, f"{job_id} missing output doc ref")

            pack = packs[job_id].data
            ver_mode = str((pack.get("verification") or {}).get("mode") or "")
            del_mode = str((pack.get("delivery") or {}).get("mode") or "")
            if ver_mode == "pre-pr" and del_mode == "wave-pr":
                self.assertIn("delivery", prompt_low, f"{job_id} missing delivery caps")
                self.assertIn("wave", prompt_low, f"{job_id} missing wave guidance")
                self.assertIn("max_prs_per_run", prompt, f"{job_id} missing max_prs_per_run")
                wave_pr_checked += 1
            elif del_mode == "rollup-issue":
                self.assertIn("rollup", prompt_low, f"{job_id} missing rollup issue instruction")
                self.assertIn("gitops", prompt_low, f"{job_id} missing primary gitops target")
                if ver_mode == "pre-pr":
                    self.assertIn(
                        "unsolicited bulk",
                        prompt_low,
                        f"{job_id} missing bulk-PR guard",
                    )
                rollup_checked += 1
            else:
                self.fail(f"{job_id}: unexpected mode combination ({ver_mode}, {del_mode})")

        self.assertEqual(wave_pr_checked, 10)
        self.assertEqual(rollup_checked, 5)

        enabled_llm_jobs = [
            j for j in jobs_list if j.get("enabled", True) and not j.get("no_agent", False)
        ]
        min_new_gap = 24 * 60
        legacy_close_found: set[tuple[int, str, str]] = set()
        monday_window_jobs: list[str] = []

        for dow in range(7):
            slots: list[tuple[int, str, str]] = []
            for job in enabled_llm_jobs:
                expr = str(job["schedule"]["expr"])
                for minute in _cron_minutes_by_dow(expr).get(dow, ()):
                    slots.append((minute, job["id"], expr))
            slots.sort()
            for idx in range(len(slots) - 1):
                m1, id1, e1 = slots[idx]
                m2, id2, e2 = slots[idx + 1]
                gap = m2 - m1
                involves_new = (id1 in new_id_set) or (id2 in new_id_set)
                if involves_new and gap < min_new_gap:
                    min_new_gap = gap
                if gap < 15:
                    if involves_new:
                        self.fail(
                            f"DOW {dow}: {id1} ({e1}) and {id2} ({e2}) fire only {gap}m apart"
                        )
                    pair = (dow, id1, id2)
                    self.assertIn(
                        pair,
                        PREEXISTING_LEGACY_CLOSE_PAIRS,
                        f"DOW {dow}: unexpected close pair {id1} ({e1}) <-> {id2} ({e2}) ({gap}m)",
                    )
                    legacy_close_found.add(pair)
            if dow == 1:
                monday_window_jobs = [
                    jid for minute, jid, _ in slots if 6 * 60 <= minute <= 10 * 60 + 30
                ]

        self.assertLessEqual(len(monday_window_jobs), 12, monday_window_jobs)
        self.assertFalse(set(monday_window_jobs) & new_id_set)
        _report(
            "cron_schedule_spread",
            enabled_llm_jobs=len(enabled_llm_jobs),
            new_jobs=len(NEW_CRON_JOB_IDS),
            wave_pr_prompts=wave_pr_checked,
            rollup_prompts=rollup_checked,
            min_new_gap_min=min_new_gap,
            monday_0600_1030_count=len(monday_window_jobs),
            legacy_close_pairs=len(legacy_close_found),
        )


if __name__ == "__main__":
    unittest.main()
