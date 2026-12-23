"""Offline unit tests for runtime_bridge, pr_risk_gate sweep, and gateway forwarding."""

from __future__ import annotations

import copy
import http.client
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parents[3]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agentic import runtime_bridge
from agentic.ledger import OUTCOME_SCHEMA, OutcomeStore
from agentic.ledger.cli import EXIT_INVALID, main as ledger_main
from agentic.signals.adapters import AdapterError
from agentic.signals.storm import StormController
import credential_proxy
import forge
import github_scan_gate


def _sample_outcome(run_id: str, *, verified: float = 0.0, modeled: float = 120.0) -> dict:
    return {
        "schema": OUTCOME_SCHEMA,
        "run_id": run_id,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "capability": "storage-csi-guard",
        "capability_kind": "conformance",
        "criteria_revision": "abc123def4567890",
        "trigger_kind": "schedule",
        "trigger_id": f"trig-{run_id}",
        "scope": {"clusters": ["prod-a"], "namespaces": ["media"], "repo": "acme/gitops"},
        "status": "verified" if verified > 0 else "proposed",
        "command_receipts": [],
        "evidence_refs": [],
        "token_usage": {
            "input_tokens": 1000,
            "output_tokens": 250,
            "model": "gemini-test",
            "cost_usd": 0.05,
        },
        "latency_ms": 420,
        "time_to_triage_s": 12.0,
        "pr": {
            "forge": "github",
            "repo": "acme/gitops",
            "number": 7,
            "url": f"https://github.com/acme/gitops/pull/{run_id}",
            "state": "merged" if verified > 0 else "open",
            "edited_by_human": False,
            "risk_level": "low",
        },
        "impact": {
            "modeled_monthly_usd": modeled,
            "verified_monthly_usd": verified,
            "findings_count": 1,
            "findings_fixed": 1 if verified > 0 else 0,
            "incidents_avoided": 0,
            "unit_notes": "unit test",
        },
        "verdict_summary": "test run",
    }


def _alertmanager_payload(
    fingerprint: str = "fp-node-1",
    alertname: str = "NodeNotReady",
    *,
    cluster: str = "prod-a",
    namespace: str = "kube-system",
    node: str = "gke-prod-a-pool-1-node-a",
) -> dict:
    return {
        "receiver": "kube-agents",
        "status": "firing",
        "groupKey": f"{{}}:{{alertname={alertname!r}}}",
        "alerts": [
            {
                "status": "firing",
                "fingerprint": fingerprint,
                "labels": {
                    "alertname": alertname,
                    "severity": "critical",
                    "cluster": cluster,
                    "namespace": namespace,
                    "node": node,
                },
                "annotations": {
                    "summary": f"{alertname} on node-a",
                    "description": "Node kubelet stopped posting status.",
                },
                "startsAt": "2026-12-20T12:00:00Z",
            }
        ],
    }


class RuntimeBridgeTests(unittest.TestCase):
    def tearDown(self) -> None:
        runtime_bridge.reset_caches()

    def test_storm_and_ledger_share_single_sqlite_db_and_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            # Seed a Session KV style table first to confirm zero collisions.
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("CREATE TABLE session_metadata (session_id TEXT PRIMARY KEY, metadata TEXT)")
                conn.commit()

            storm = StormController(db_path=db_path)
            store = OutcomeStore(db_path)
            store.record(_sample_outcome("run-persist-1", verified=250.0, modeled=0.0))
            storm.close()

            with closing(sqlite3.connect(db_path)) as conn:
                tables = {
                    row[0]
                    for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
            self.assertTrue({"session_metadata", "outcome_runs", "episodes"}.issubset(tables))

            # Reopen via runtime_bridge after clearing caches.
            runtime_bridge.reset_caches()
            summary = runtime_bridge.value_summary(db_path, days=30, host_monthly_usd=0.0)
            self.assertEqual(summary["totals"]["runs_total"], 1)
            self.assertEqual(summary["totals"]["verified_monthly_usd"], 250.0)

    def test_ingest_signal_dispatch_dedup_unknown_and_skill_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            with mock.patch.dict(os.environ, {runtime_bridge.SIGNALS_CONFIG_FILE_ENV: ""}):
                results1, body1, retry1 = runtime_bridge.ingest_signal(
                    db_path, "alertmanager", _alertmanager_payload()
                )
                self.assertIsNone(retry1)
                self.assertEqual(len(runtime_bridge.dispatchable_entries(results1)), 1)
                self.assertGreaterEqual(body1.get("received", 1), 1)

                # Identical alert is deduplicated.
                results2, _, retry2 = runtime_bridge.ingest_signal(
                    db_path, "alertmanager", _alertmanager_payload()
                )
                self.assertIsNone(retry2)
                self.assertEqual(runtime_bridge.dispatchable_entries(results2), [])

                stats = runtime_bridge.signal_stats(db_path)
                self.assertIn("alertmanager", stats["adapters"])
                self.assertEqual(stats["sources"], [])

                with self.assertRaises(AdapterError):
                    runtime_bridge.ingest_signal(db_path, "no-such-adapter", {})
                with self.assertRaises(AdapterError):
                    runtime_bridge.ingest_signal(db_path, "../bad", {})

        self.assertEqual(runtime_bridge.skill_for_signal({"kind": "alert"}), "cross-plane-investigator")
        self.assertEqual(runtime_bridge.skill_for_signal({"kind": "advisory"}), "impact-advisor")
        self.assertEqual(runtime_bridge.skill_for_signal({"kind": "pr-event"}), "change-impact-reviewer")
        self.assertEqual(runtime_bridge.skill_for_signal({"kind": "drift"}), "conformance-auditor")

    def test_ingest_signal_custom_config_rate_limit_and_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            cfg_path = Path(tmp) / "signals.yaml"
            cfg_path.write_text(
                yaml.safe_dump(
                    {
                        "sources": {
                            "prod-alerts": {
                                "adapter": "alertmanager",
                                "budget_per_hour": 1,
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            results1, _, retry1 = runtime_bridge.ingest_signal(
                db_path, "prod-alerts", _alertmanager_payload("fp-1", "AlertOne"), config_path=cfg_path
            )
            self.assertIsNone(retry1)
            self.assertEqual(len(runtime_bridge.dispatchable_entries(results1)), 1)

            # Second distinct alert on a different cluster/namespace hits the hourly budget of 1.
            results2, _, retry2 = runtime_bridge.ingest_signal(
                db_path,
                "prod-alerts",
                _alertmanager_payload(
                    "fp-2", "AlertTwo", cluster="prod-b", namespace="payments", node="gke-prod-b-node-1"
                ),
                config_path=cfg_path,
            )
            self.assertEqual(runtime_bridge.dispatchable_entries(results2), [])
            self.assertIsNotNone(retry2)
            self.assertGreaterEqual(retry2 or 0, 1)

            # Unlisted source is rejected when config.sources is non-empty.
            with self.assertRaises(AdapterError):
                runtime_bridge.ingest_signal(
                    db_path, "alertmanager", _alertmanager_payload("fp-3"), config_path=cfg_path
                )

    def test_ledger_cli_defaults_db_to_session_kv_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            in_path = Path(tmp) / "outcome.json"
            in_path.write_text(json.dumps(_sample_outcome("cli-env-1", verified=80.0)), encoding="utf-8")

            err = io.StringIO()
            with mock.patch.dict(os.environ, {"SESSION_KV_DB_PATH": ""}), redirect_stderr(err):
                code = ledger_main(["summary"])
            self.assertEqual(code, EXIT_INVALID)

            out = io.StringIO()
            with mock.patch.dict(os.environ, {"SESSION_KV_DB_PATH": str(db_path)}), redirect_stdout(out):
                self.assertEqual(ledger_main(["record", "--input", str(in_path)]), 0)
            out2 = io.StringIO()
            with mock.patch.dict(os.environ, {"SESSION_KV_DB_PATH": str(db_path)}), redirect_stdout(out2):
                self.assertEqual(ledger_main(["summary", "--format", "json"]), 0)
            parsed = json.loads(out2.getvalue())
            self.assertEqual(parsed["totals"]["runs_total"], 1)
            self.assertEqual(parsed["totals"]["verified_monthly_usd"], 80.0)

    def test_github_pr_gitlab_mr_and_dispatch_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            gh_open = {
                "action": "opened",
                "number": 88,
                "repository": {"full_name": "acme/gitops"},
                "pull_request": {
                    "number": 88,
                    "title": "Bump GKE pool",
                    "body": "Test PR",
                    "html_url": "https://github.com/acme/gitops/pull/88",
                    "head": {"ref": "feat/pool", "sha": "deadbeef1234567890"},
                    "base": {"ref": "main"},
                    "user": {"login": "alice", "type": "User"},
                    "draft": False,
                },
            }
            with (
                mock.patch.dict(os.environ, {runtime_bridge.SIGNALS_CONFIG_FILE_ENV: ""}),
                mock.patch.object(runtime_bridge, "DEFAULT_SIGNALS_CONFIG_PATH", str(Path(tmp) / "absent.yaml")),
            ):
                res, _, _ = runtime_bridge.ingest_signal(db_path, "github-pr", gh_open)
                disp = runtime_bridge.dispatchable_entries(res)
                self.assertEqual(len(disp), 1)
                self.assertEqual(disp[0]["signal"]["kind"], "pr-event")
                self.assertEqual(disp[0]["signal"]["labels"]["head_sha"], "deadbeef1234567890")

                # Non-firing action (labeled) is skipped by dispatchable_entries.
                gh_label = json.loads(json.dumps(gh_open))
                gh_label["action"] = "labeled"
                gh_label["pull_request"]["head"]["sha"] = "111122223333"
                res_lbl, _, _ = runtime_bridge.ingest_signal(db_path, "github-pr", gh_label)
                self.assertEqual(runtime_bridge.dispatchable_entries(res_lbl), [])

                # Same-repo agent-authored branch is skipped to prevent self-gating loops.
                gh_self = json.loads(json.dumps(gh_open))
                gh_self["pull_request"]["head"]["ref"] = "platform-agent/fix-pdb"
                gh_self["pull_request"]["head"]["sha"] = "444455556666"
                gh_self["pull_request"]["head"]["repo"] = {"full_name": "acme/gitops"}
                res_self, _, _ = runtime_bridge.ingest_signal(db_path, "github-pr", gh_self)
                self.assertEqual(runtime_bridge.dispatchable_entries(res_self), [])

                # Deleted-fork PR (head.repo=None) with platform-agent/ branch MUST NOT be skipped.
                gh_deleted_fork = json.loads(json.dumps(gh_open))
                gh_deleted_fork["pull_request"]["head"]["ref"] = "platform-agent/fix-pdb"
                gh_deleted_fork["pull_request"]["head"]["sha"] = "777788889999"
                gh_deleted_fork["pull_request"]["head"]["repo"] = None
                res_del_fork, _, _ = runtime_bridge.ingest_signal(db_path, "github-pr", gh_deleted_fork)
                self.assertEqual(len(runtime_bridge.dispatchable_entries(res_del_fork)), 1)

                # GitLab MR open dispatches cleanly.
                gl_open = {
                    "object_kind": "merge_request",
                    "user": {"username": "bob"},
                    "project": {"path_with_namespace": "acme/gitops"},
                    "object_attributes": {
                        "iid": 12,
                        "action": "open",
                        "title": "Add Gateway",
                        "description": "Dual-run",
                        "url": "https://gitlab.example.com/acme/gitops/-/merge_requests/12",
                        "source_branch": "feat/gw",
                        "target_branch": "main",
                        "last_commit": {"id": "abcdef1234567890"},
                        "draft": False,
                    },
                }
                res_gl, _, _ = runtime_bridge.ingest_signal(db_path, "gitlab-mr", gl_open)
                self.assertEqual(len(runtime_bridge.dispatchable_entries(res_gl)), 1)

    def test_match_packs_for_signal_and_all_24_packs_are_proactive(self) -> None:
        caps_dir = SCRIPTS_DIR.parent / "capabilities"
        packs = runtime_bridge.get_capability_packs(caps_dir)
        self.assertEqual(len(packs), 24)
        for name, pack in packs.items():
            tr = pack.data.get("triggers") or {}
            has_sched = bool((tr.get("schedule") or {}).get("enabled"))
            has_events = bool(tr.get("events"))
            has_pr = bool(tr.get("pr"))
            self.assertTrue(has_sched or has_events or has_pr, f"{name} is stranded as chat-only")

        cert_matches = runtime_bridge.match_packs_for_signal(
            {"kind": "k8s-event", "reason": "SecretSyncedError", "severity": "warning", "state": "firing"},
            builtin_dir=caps_dir,
        )
        self.assertEqual(cert_matches[0]["name"], "cert-and-secret-expiry")
        self.assertEqual(
            runtime_bridge.skill_for_signal({"kind": "k8s-event"}, cert_matches), "impact-advisor"
        )

        pm_matches = runtime_bridge.match_packs_for_signal(
            {"kind": "alert", "reason": "CoreDNSDown", "severity": "critical", "state": "resolved"},
            builtin_dir=caps_dir,
        )
        self.assertEqual([m["name"] for m in pm_matches], ["blameless-postmortem"])
        self.assertTrue(pm_matches[0]["proactive_issue"])
        self.assertEqual(
            runtime_bridge.match_packs_for_signal(
                {"kind": "alert", "reason": "HighCPU", "severity": "warning", "state": "resolved"},
                builtin_dir=caps_dir,
            ),
            [],
        )

        pr_matches = runtime_bridge.match_packs_for_signal({"kind": "pr-event", "state": "firing"}, builtin_dir=caps_dir)
        self.assertEqual([m["name"] for m in pr_matches[:2]], ["gke-change-impact-preflight", "iac-pr-risk-gate"])
        self.assertIn("storage-csi-guard", {m["name"] for m in pr_matches})

    def test_default_signals_config_path_used_when_env_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            cfg_path = Path(tmp) / "signals.yaml"
            cfg_path.write_text(
                yaml.safe_dump({"sources": {"only-alerts": {"adapter": "alertmanager"}}}),
                encoding="utf-8",
            )
            with (
                mock.patch.dict(os.environ, {runtime_bridge.SIGNALS_CONFIG_FILE_ENV: ""}),
                mock.patch.object(runtime_bridge, "DEFAULT_SIGNALS_CONFIG_PATH", str(cfg_path)),
            ):
                stats = runtime_bridge.signal_stats(db_path)
                self.assertEqual(stats["sources"], ["only-alerts"])


class _FakeForgeProvider:
    def __init__(
        self,
        prs_by_repo: dict[str, list[forge.PullRequest]],
        viewer: str = "kube-agent-bot",
        comments_by_pr: dict[tuple[str, int], list[forge.Comment]] | None = None,
    ) -> None:
        self._prs = prs_by_repo
        self._viewer = viewer
        self._comments = comments_by_pr or {}

    def viewer_login(self, repo: str) -> str:
        return self._viewer

    def list_open_prs(self, repo: str) -> list[forge.PullRequest]:
        return list(self._prs.get(repo, []))

    def list_comments(self, repo: str, pr: forge.PullRequest) -> list[forge.Comment]:
        return list(self._comments.get((repo, pr.number), []))


class PrRiskGateSweepTests(unittest.TestCase):
    def test_sweep_filters_dedups_settles_and_refires_on_new_sha(self) -> None:
        repo = "acme/gitops"
        sha1 = "1111222233334444555566667777888899990000"
        sha2 = "aaaabbbbccccddddeeeeffff0000111122223333"
        prs = [
            forge.PullRequest(number=1, head_ref="feat/human", author="alice", head_sha=sha1),
            forge.PullRequest(number=2, head_ref="agent/fix", author="kube-agent-bot", head_sha=sha1),
            forge.PullRequest(number=3, head_ref="feat/ignored", author="bob", labels=(forge.IGNORE_LABEL,), head_sha=sha1),
            forge.PullRequest(number=4, head_ref="feat/nosha", author="carol", head_sha=""),
        ]
        provider = _FakeForgeProvider({repo: prs})

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = {"HERMES_HOME": str(home), "PR_RISK_GATE_ENABLED": "true", "PR_RISK_GATE_MAX_PER_TICK": "3"}
            with (
                mock.patch.dict(os.environ, env),
                mock.patch("gitops_workspace.get_managed_repos", return_value=[repo]),
                mock.patch.object(forge, "provider_for", return_value=provider),
                mock.patch.object(forge, "is_agent_pull_request", side_effect=lambda pr, r, v: pr.author == v),
            ):
                # dry_run does not persist seen file.
                dry = github_scan_gate.sweep_pr_risk_gate(dry_run=True)
                self.assertEqual(len(dry.cards), 1)
                self.assertIn(sha1[:12], dry.cards[0].body)
                if dry.settle:
                    dry.settle(True)
                seen_file = home / github_scan_gate.PR_RISK_GATE_RECORD
                self.assertFalse(seen_file.exists())

                # settle(False) does not persist seen file.
                failed = github_scan_gate.sweep_pr_risk_gate()
                self.assertEqual(len(failed.cards), 1)
                if failed.settle:
                    failed.settle(False)
                self.assertFalse(seen_file.exists())

                # settle(True) persists; next tick emits 0 cards.
                ok = github_scan_gate.sweep_pr_risk_gate()
                self.assertEqual(len(ok.cards), 1)
                assert ok.settle is not None
                ok.settle(True)
                self.assertTrue(seen_file.exists())
                self.assertEqual(github_scan_gate.sweep_pr_risk_gate().cards, [])

                # New head SHA re-fires.
                prs[0] = forge.PullRequest(number=1, head_ref="feat/human", author="alice", head_sha=sha2)
                provider._prs[repo] = prs
                updated = github_scan_gate.sweep_pr_risk_gate()
                self.assertEqual(len(updated.cards), 1)
                self.assertIn(sha2[:12], updated.cards[0].body)

    def test_sweep_skips_viewer_marked_pr_but_not_spoofed_marker(self) -> None:
        repo = "acme/gitops"
        sha = "1234567890abcdef1234567890abcdef12345678"
        marker = f"<!-- kube-agents-pr-gate:{sha[:12]} -->"
        pr_reviewed = forge.PullRequest(number=10, head_ref="feat/ok", author="alice", head_sha=sha)
        pr_spoofed = forge.PullRequest(number=11, head_ref="feat/spoof", author="mallory", head_sha=sha)
        comments = {
            (repo, 10): [forge.Comment(ref="c1", numeric_id=1, author="kube-agent-bot[bot]", body=f"{marker}\nPASS", can_write=True, can_write_known=True, created_at="", kind="issue")],
            (repo, 11): [forge.Comment(ref="c2", numeric_id=2, author="mallory", body=f"{marker}\nPASS", can_write=False, can_write_known=True, created_at="", kind="issue")],
        }
        provider = _FakeForgeProvider({repo: [pr_reviewed, pr_spoofed]}, comments_by_pr=comments)
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HERMES_HOME": tmp, "PR_RISK_GATE_ENABLED": "true", "PR_RISK_GATE_MAX_PER_TICK": "5"}
            with (
                mock.patch.dict(os.environ, env),
                mock.patch("gitops_workspace.get_managed_repos", return_value=[repo]),
                mock.patch.object(forge, "provider_for", return_value=provider),
                mock.patch.object(forge, "is_agent_pull_request", return_value=False),
            ):
                res = github_scan_gate.sweep_pr_risk_gate()
                self.assertEqual([c.title for c in res.cards], [f"Review PR risk for {repo}#11 ({sha[:12]})"])
                # Remove spoofed PR; reviewed PR alone still persists seen without queuing a card.
                provider._prs[repo] = [pr_reviewed]
                res2 = github_scan_gate.sweep_pr_risk_gate()
                self.assertEqual(res2.cards, [])
                seen = json.loads((Path(tmp) / github_scan_gate.PR_RISK_GATE_RECORD).read_text(encoding="utf-8"))
                entry = seen.get(f"{repo}#10")
                recorded_sha = entry.get("sha") if isinstance(entry, dict) else entry
                self.assertEqual(recorded_sha, sha)

    def test_sweep_skips_inflight_push_review_without_marking_seen_and_retries_after_grace(self) -> None:
        repo = "acme/gitops"
        sha = "abcdef0123456789abcdef0123456789abcdef01"
        gl_sha = "fedcba9876543210fedcba9876543210fedcba98"
        pr_gh = forge.PullRequest(number=42, head_ref="feat/tf", author="alice", head_sha=sha)
        provider = _FakeForgeProvider({repo: [pr_gh]})
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            cfg_path = Path(tmp) / "signals.yaml"
            cfg_path.write_text(
                yaml.safe_dump({
                    "sources": {
                        "custom-gh-pr": {"adapter": "github-pr"},
                        "gitlab-mr": {"adapter": "gitlab-mr"},
                    }
                }),
                encoding="utf-8",
            )
            gh_payload = {
                "action": "opened",
                "number": 42,
                "repository": {"full_name": repo},
                "pull_request": {
                    "number": 42,
                    "title": "TF change",
                    "head": {"ref": "feat/tf", "sha": sha, "repo": {"full_name": repo}},
                    "base": {"ref": "main"},
                },
            }
            gl_payload = {
                "object_attributes": {
                    "action": "open",
                    "iid": 9,
                    "title": "MR change",
                    "source_branch": "feat/mr",
                    "target_branch": "main",
                    "last_commit": {"id": gl_sha},
                },
                "project": {"path_with_namespace": repo},
            }
            runtime_bridge.ingest_signal(db_path, "custom-gh-pr", gh_payload, config_path=cfg_path)
            runtime_bridge.ingest_signal(db_path, "gitlab-mr", gl_payload, config_path=cfg_path)
            self.assertTrue(runtime_bridge.has_recent_pr_event(db_path, repo, 42, sha, max_age_seconds=900))
            self.assertTrue(runtime_bridge.has_recent_pr_event(db_path, repo, 9, gl_sha, max_age_seconds=900))
            self.assertFalse(runtime_bridge.has_recent_pr_event(db_path, repo, 42, "0" * 40, max_age_seconds=900))
            self.assertFalse(runtime_bridge.has_recent_pr_event(Path(tmp) / "missing.db", repo, 42, sha))

            env = {
                "HERMES_HOME": tmp,
                "PR_RISK_GATE_ENABLED": "true",
                "PR_RISK_GATE_MAX_PER_TICK": "5",
                "SESSION_KV_DB_PATH": str(db_path),
            }
            with (
                mock.patch.dict(os.environ, env),
                mock.patch("gitops_workspace.get_managed_repos", return_value=[repo]),
                mock.patch.object(forge, "provider_for", return_value=provider),
                mock.patch.object(forge, "is_agent_pull_request", return_value=False),
            ):
                res = github_scan_gate.sweep_pr_risk_gate()
                self.assertEqual(res.cards, [])
                # Must NOT persist seen while in-flight so a crashed push card is retried after grace.
                self.assertFalse((Path(tmp) / github_scan_gate.PR_RISK_GATE_RECORD).exists())
                # Once grace window expires with no bot comment, poll queues the fallback card.
                with mock.patch.object(github_scan_gate, "PR_RISK_GATE_PUSH_GRACE_SECONDS", 0):
                    res_retry = github_scan_gate.sweep_pr_risk_gate()
                    self.assertEqual(len(res_retry.cards), 1)

    def test_pr_labeled_does_not_dedup_ready_or_spend_budget_and_forks_not_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            cfg_path = Path(tmp) / "signals.yaml"
            cfg_path.write_text(yaml.safe_dump({"sources": {"github-pr": {"adapter": "github-pr", "budget_per_hour": 2}}}), encoding="utf-8")
            base_pr = {
                "action": "labeled",
                "number": 77,
                "repository": {"full_name": "acme/gitops"},
                "pull_request": {
                    "number": 77,
                    "title": "Draft",
                    "head": {"ref": "feat/x", "sha": "deadbeef12345678", "repo": {"full_name": "acme/gitops"}},
                    "base": {"ref": "main"},
                    "user": {"login": "alice"},
                },
            }
            r_lbl, _, _ = runtime_bridge.ingest_signal(db_path, "github-pr", base_pr, config_path=cfg_path)
            self.assertEqual(r_lbl[0]["decision"], "filtered")
            self.assertEqual(runtime_bridge.dispatchable_entries(r_lbl), [])

            r_self_payload = json.loads(json.dumps(base_pr))
            r_self_payload["action"] = "opened"
            r_self_payload["pull_request"]["head"]["ref"] = "platform-agent/fix-1"
            r_self, _, _ = runtime_bridge.ingest_signal(db_path, "github-pr", r_self_payload, config_path=cfg_path)
            self.assertEqual(r_self[0]["decision"], "filtered")

            # Same SHA as labeled must still dispatch (budget 2 untouched by labeled + self).
            r_rdy_payload = dict(base_pr, action="ready_for_review")
            r_rdy, _, _ = runtime_bridge.ingest_signal(db_path, "github-pr", r_rdy_payload, config_path=cfg_path)
            self.assertEqual(r_rdy[0]["decision"], "dispatch")
            self.assertEqual(len(runtime_bridge.dispatchable_entries(r_rdy)), 1)

            # Fork PR mimicking platform-agent/ branch name MUST NOT be skipped.
            r_fork_payload = json.loads(json.dumps(base_pr))
            r_fork_payload["action"] = "opened"
            r_fork_payload["number"] = 78
            r_fork_payload["pull_request"]["number"] = 78
            r_fork_payload["pull_request"]["head"] = {
                "ref": "platform-agent/spoof",
                "sha": "cafebabe12345678",
                "repo": {"full_name": "evil/gitops-fork"},
            }
            r_fork, _, _ = runtime_bridge.ingest_signal(db_path, "github-pr", r_fork_payload, config_path=cfg_path)
            self.assertEqual(r_fork[0]["decision"], "dispatch")
            self.assertEqual(len(runtime_bridge.dispatchable_entries(r_fork)), 1)

    def test_sweep_respects_disabled_flag_and_max_per_tick(self) -> None:
        repo = "acme/gitops"
        sha = "1234567890abcdef1234567890abcdef12345678"
        prs = [
            forge.PullRequest(number=i, head_ref=f"feat/{i}", author="alice", head_sha=sha)
            for i in range(1, 6)
        ]
        provider = _FakeForgeProvider({repo: prs})
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.dict(os.environ, {"HERMES_HOME": tmp, "PR_RISK_GATE_ENABLED": "false"}),
                mock.patch("gitops_workspace.get_managed_repos", return_value=[repo]),
                mock.patch.object(forge, "provider_for", return_value=provider),
            ):
                self.assertEqual(github_scan_gate.sweep_pr_risk_gate().cards, [])

            with (
                mock.patch.dict(
                    os.environ,
                    {"HERMES_HOME": tmp, "PR_RISK_GATE_ENABLED": "true", "PR_RISK_GATE_MAX_PER_TICK": "2"},
                ),
                mock.patch("gitops_workspace.get_managed_repos", return_value=[repo]),
                mock.patch.object(forge, "provider_for", return_value=provider),
                mock.patch.object(forge, "is_agent_pull_request", return_value=False),
            ):
                self.assertEqual(len(github_scan_gate.sweep_pr_risk_gate().cards), 2)


class GatewaySessionKVForwardingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kv_requests: list[tuple[str, str, str, bytes]] = []
        self.upstream_requests: list[tuple[str, str]] = []
        kv_log = self.kv_requests
        up_log = self.upstream_requests

        class _FakeKV(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                kv_log.append(("GET", self.path, self.headers.get("Authorization", ""), b""))
                if self.path.startswith("/v1/value/export.csv"):
                    data = b"capability,runs\nstorage-csi-guard,1\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                data = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(n)
                kv_log.append(("POST", self.path, self.headers.get("Authorization", ""), body))
                data = json.dumps({"accepted": True, "path": self.path}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        class _FakeUpstream(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0"))
                if n:
                    self.rfile.read(n)
                up_log.append(("POST", self.path))
                data = b'{"error":"not found"}'
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.kv_srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeKV)
        self.up_srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeUpstream)
        kv_port = self.kv_srv.server_address[1]
        up_port = self.up_srv.server_address[1]

        class _Proxy(credential_proxy.AgentAPIProxyHandler):
            external_key = "ext-secret-key"
            upstream_key = "up-secret-key"
            upstream_host = "127.0.0.1"
            upstream_port = up_port
            session_kv_host = "127.0.0.1"
            session_kv_port = kv_port

            def log_message(self, format: str, *args: object) -> None:
                return

        self.proxy_srv = ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
        self.proxy_port = self.proxy_srv.server_address[1]
        for srv in (self.kv_srv, self.up_srv, self.proxy_srv):
            t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            t.start()

    def tearDown(self) -> None:
        for srv in (self.proxy_srv, self.kv_srv, self.up_srv):
            srv.shutdown()
            srv.server_close()

    def _req(
        self,
        method: str,
        path: str,
        *,
        token: str | None = "ext-secret-key",
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy_port, timeout=5)
        try:
            headers = dict(extra_headers or {})
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            if body is not None:
                headers.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()

    def test_forwards_allowlisted_value_and_signal_routes_and_enforces_auth(self) -> None:
        with mock.patch.dict(os.environ, {"SESSION_KV_API_KEY": "kv-secret"}):
            # Missing / wrong key rejected.
            status, _, _ = self._req("GET", "/api/value", token=None)
            self.assertEqual(status, HTTPStatus.UNAUTHORIZED)
            status, _, _ = self._req("GET", "/api/value", token="wrong")
            self.assertEqual(status, HTTPStatus.UNAUTHORIZED)

            # GET /api/value?days=7 -> /v1/value?days=7 with kv-secret.
            status, hdrs, raw = self._req("GET", "/api/value?days=7")
            self.assertEqual(status, HTTPStatus.OK)
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(json.loads(raw)["path"], "/v1/value?days=7")
            self.assertEqual(self.kv_requests[-1][2], "Bearer kv-secret")

            # GET /api/value/export.csv preserves CSV content-type.
            status, hdrs, raw = self._req("GET", "/api/value/export.csv")
            self.assertEqual(status, HTTPStatus.OK)
            self.assertIn("text/csv", hdrs.get("content-type", ""))
            self.assertIn(b"storage-csi-guard", raw)

            # GET /v1/signals/stats and POST /v1/signals/alertmanager.
            status, _, _ = self._req("GET", "/v1/signals/stats")
            self.assertEqual(status, HTTPStatus.OK)
            payload = b'{"alerts":[]}'
            status, _, raw = self._req("POST", "/v1/signals/alertmanager", body=payload)
            self.assertEqual(status, HTTPStatus.OK)
            self.assertEqual(self.kv_requests[-1], ("POST", "/v1/signals/alertmanager", "Bearer kv-secret", payload))

            # Invalid source rejected with 400.
            status, _, _ = self._req("POST", "/v1/signals/BAD_SOURCE!", body=b"{}")
            self.assertEqual(status, HTTPStatus.BAD_REQUEST)

            # Oversized Content-Length rejected with 413 (no KV hit).
            kv_before = len(self.kv_requests)
            status, _, _ = self._req(
                "POST",
                "/v1/signals/alertmanager",
                body=b"",
                extra_headers={"Content-Length": str(credential_proxy.AGENT_API_SIGNAL_MAX_BYTES + 1)},
            )
            self.assertEqual(status, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            self.assertEqual(len(self.kv_requests), kv_before)

            # POST /api/value/runs is NOT forwarded to Session KV.
            kv_before = len(self.kv_requests)
            self._req("POST", "/api/value/runs", body=b"{}")
            self.assertEqual(len(self.kv_requests), kv_before)

    def test_fails_closed_when_session_kv_key_unset_and_rejects_crlf(self) -> None:
        with mock.patch.dict(os.environ, {"SESSION_KV_API_KEY": ""}):
            status, _, _ = self._req("GET", "/api/value")
            self.assertEqual(status, HTTPStatus.SERVICE_UNAVAILABLE)

        # Direct call checks CRLF guard in _proxy_session_kv.
        handler = object.__new__(credential_proxy.AgentAPIProxyHandler)
        handler.command = "GET"
        handler.send_error = mock.MagicMock()
        with mock.patch.dict(os.environ, {"SESSION_KV_API_KEY": "kv-secret"}):
            handler._proxy_session_kv("/v1/value", "days=7\r\nX-Injected: 1", None)
        handler.send_error.assert_called_once_with(HTTPStatus.BAD_REQUEST)


class RuntimeBridgeScalePhase2Tests(unittest.TestCase):
    def tearDown(self) -> None:
        runtime_bridge.reset_caches()

    def test_sibling_db_isolation_and_shared_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("CREATE TABLE session_metadata (session_id TEXT PRIMARY KEY, metadata TEXT)")
                conn.commit()

            with mock.patch.dict(os.environ, {runtime_bridge.SIGNALS_CONFIG_FILE_ENV: "", "AGENTIC_SHARED_DB": "0"}):
                runtime_bridge.value_record(db_path, _sample_outcome("iso-1", verified=10.0))
                runtime_bridge.ingest_signal(
                    db_path,
                    "github-pr",
                    {
                        "action": "opened",
                        "number": 5,
                        "repository": {"full_name": "acme/repo"},
                        "pull_request": {
                            "number": 5,
                            "title": "PR",
                            "head": {"ref": "feat/a", "sha": "1111222233334444"},
                            "base": {"ref": "main"},
                        },
                    },
                )
                self.assertTrue((Path(tmp) / "outcome_ledger.db").is_file())
                self.assertTrue((Path(tmp) / "signals_storm.db").is_file())
                self.assertTrue(
                    runtime_bridge.has_recent_pr_event(db_path, "acme/repo", 5, "1111222233334444")
                )
                with closing(sqlite3.connect(db_path)) as conn:
                    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertNotIn("episodes", tables)
                self.assertNotIn("outcome_runs", tables)

            runtime_bridge.reset_caches()
            with mock.patch.dict(os.environ, {runtime_bridge.SIGNALS_CONFIG_FILE_ENV: "", "AGENTIC_SHARED_DB": "1"}):
                self.assertEqual(runtime_bridge.resolve_signals_db_path(db_path), db_path.resolve())
                self.assertEqual(runtime_bridge.resolve_ledger_db_path(db_path), db_path.resolve())

    def test_verified_openings_reported_separately_from_capability_runs(self) -> None:
        from datetime import timedelta
        from agentic.ledger import evidence

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            now = datetime.now(timezone.utc)
            opened = (now - timedelta(minutes=3)).isoformat()
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("CREATE TABLE proposals_opened(url TEXT PRIMARY KEY, origin TEXT, opened_at TEXT)")
                conn.executemany("INSERT INTO proposals_opened VALUES (?, ?, ?)", [
                    ("https://github.com/acme/gitops/pull/7", "audit", opened),
                    ("https://github.com/acme/gitops/pull/8", "console", opened),
                    ("https://github.com/acme/gitops/pull/9", "other", opened),
                    ("https://github.com/acme/gitops/issues/10", "console", opened),
                    ("https://github.com/acme/gitops/pull/11", "chat", (now - timedelta(days=8)).isoformat()),
                    ("https://github.com/acme/gitops/pull/12", "unknown", opened),
                ])
                conn.commit()
            runtime_bridge.value_record(db_path, _sample_outcome("only-capability-run"))
            summary = runtime_bridge.value_summary(db_path, days=7)
            self.assertEqual(summary["totals"]["runs_total"], 1)
            self.assertEqual(summary["totals"]["prs_opened"], 1)
            self.assertEqual(summary["totals"]["verified_monthly_usd"], 0)
            self.assertIn("proposal_activity", summary)
            observed = summary["proposal_activity"]
            self.assertEqual(observed["opened"], 2)
            self.assertEqual(observed["by_origin"], {"audit": 1, "console": 1})
            self.assertEqual(observed["by_state"]["unknown"], 2)
            self.assertEqual(summary["report_sha256"], evidence.compute_report_sha256(summary))
            self.assertNotIn("proposal_activity", runtime_bridge.value_summary(db_path, days=7, pack="storage-csi-guard"))
            _, md = runtime_bridge.value_export(db_path, "md", days=7)
            self.assertIn("2 confirmed GitHub openings", md)
            self.assertIn("2 unknown", md)
            _, csv_text = runtime_bridge.value_export(db_path, "csv", days=7)
            self.assertIn("confirmed_github_openings", csv_text)

    def test_watcher_closure_reaches_existing_run_without_synthesizing_a_run(self) -> None:
        from datetime import timedelta
        import post_merge_check

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            now = datetime.now(timezone.utc)
            repo = "https://github.com/acme/gitops"
            runtime_bridge.value_record(db_path, _sample_outcome("existing"))
            for number in (9, 10, 11):
                extra = _sample_outcome(f"unverified-{number}")
                extra["pr"].update(number=number, url=f"{repo}/pull/{number}")
                runtime_bridge.value_record(db_path, extra)
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("CREATE TABLE proposals_opened(url TEXT PRIMARY KEY, origin TEXT, opened_at TEXT)")
                conn.execute("CREATE TABLE post_merge_records(url TEXT PRIMARY KEY, repo TEXT, number INTEGER, "
                             "kind TEXT, opened_at TEXT, closed_at TEXT, merged_at TEXT, merge_checked_at TEXT, outcome TEXT)")
                conn.executemany("INSERT INTO proposals_opened VALUES (?, ?, ?)", [
                    (f"{repo}/pull/7", "other", (now - timedelta(days=2)).isoformat()),
                    (f"{repo}/pull/8", "console", (now - timedelta(minutes=3)).isoformat()),
                    (f"{repo}/pull/9", "other", (now - timedelta(days=1)).isoformat()),
                    (f"{repo}/pull/10", "other", (now - timedelta(days=1)).isoformat()),
                    (f"{repo}/pull/12", "other", (now - timedelta(days=1)).isoformat()),
                ])
                conn.commit()

                def sync(repo_url, number, state, **kwargs):
                    self.assertNotIn("status", kwargs)
                    self.assertNotIn("verified_monthly_usd", kwargs)
                    runtime_bridge.value_sync_pr_outcome(db_path, repo_url, number, state, **kwargs)
                    return True

                checked = []

                def view(repo_url, number):
                    checked.append(number)
                    return {
                        "url": f"{repo_url}/pull/{number}", "number": number,
                        "author": "unrelated" if number == 9 else "agent[bot]",
                        "sourceRepo": "fork/gitops" if number == 10 else "acme/gitops",
                        "source": "platform-agent/change", "closed": now.isoformat(),
                        "state": "merged" if number == 8 else "closed",
                    }

                with (
                    mock.patch.object(post_merge_check, "sync_value_pr_state", side_effect=sync) as send,
                    mock.patch.object(post_merge_check, "forge_login", create=True, return_value="agent") as viewer,
                ):
                    post_merge_check.notice_merges(conn, view, now)
                self.assertCountEqual(checked, [7, 8, 9, 10])
                self.assertCountEqual([call.args[1] for call in send.call_args_list], [7, 8])
                viewer.assert_called_once_with(repo)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM post_merge_records").fetchone()[0], 0)
            summary = runtime_bridge.value_summary(db_path, days=7)
            self.assertEqual(summary["totals"]["prs_closed"], 1)
            self.assertEqual(summary["totals"]["runs_total"], 4)
            self.assertEqual(summary["totals"]["runs_by_status"]["verified"], 0)
            self.assertEqual(summary["proposal_activity"]["by_state"]["merged"], 1)
            self.assertEqual(summary["proposal_activity"]["by_state"]["closed"], 0)

    def test_value_summary_and_refinements_ttl_cache_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            runtime_bridge.value_record(db_path, _sample_outcome("cache-1", verified=50.0))
            with (
                mock.patch.object(
                    runtime_bridge.aggregator,
                    "summarize_outcomes",
                    wraps=runtime_bridge.aggregator.summarize_outcomes,
                ) as sum_spy,
                mock.patch.object(
                    runtime_bridge.refinement,
                    "detect_refinements",
                    wraps=runtime_bridge.refinement.detect_refinements,
                ) as ref_spy,
            ):
                s1 = runtime_bridge.value_summary(db_path, days=30, host_monthly_usd=0.0)
                s2 = runtime_bridge.value_summary(db_path, days=30, host_monthly_usd=0.0)
                self.assertEqual(sum_spy.call_count, 1)
                self.assertEqual(s1["totals"]["runs_total"], 1)
                # Mutating caller dict does not poison cache.
                s1["totals"]["runs_total"] = 999
                self.assertEqual(s2["totals"]["runs_total"], 1)

                runtime_bridge.value_refinements(db_path, days=30)
                runtime_bridge.value_refinements(db_path, days=30)
                self.assertEqual(ref_spy.call_count, 1)
                sum_before_record = sum_spy.call_count

                # value_record invalidates both caches immediately.
                runtime_bridge.value_record(db_path, _sample_outcome("cache-2", verified=25.0))
                s3 = runtime_bridge.value_summary(db_path, days=30, host_monthly_usd=0.0)
                self.assertEqual(sum_spy.call_count, sum_before_record + 1)
                self.assertEqual(s3["totals"]["runs_total"], 2)
                runtime_bridge.value_refinements(db_path, days=30)
                self.assertEqual(ref_spy.call_count, 2)

    def test_match_packs_pr_dict_paths_and_cap(self) -> None:
        from types import SimpleNamespace

        fake_packs = {
            "iac-pr-risk-gate": SimpleNamespace(
                name="iac-pr-risk-gate",
                data={"skill": "change-impact-reviewer", "triggers": {"pr": True}, "verification": {"mode": "advisory"}},
            ),
            "gke-change-impact-preflight": SimpleNamespace(
                name="gke-change-impact-preflight",
                data={"skill": "change-impact-reviewer", "triggers": {"pr": {"enabled": True, "paths": ["**/*.tf"]}}},
            ),
            "backup-dr-readiness": SimpleNamespace(
                name="backup-dr-readiness",
                data={"skill": "conformance-auditor", "triggers": {"pr": {"enabled": True, "paths": ["**/backup*"]}}},
            ),
            "disabled-pack": SimpleNamespace(
                name="disabled-pack",
                data={"skill": "conformance-auditor", "triggers": {"pr": {"enabled": False, "paths": ["**/*"]}}},
            ),
        }
        with mock.patch.object(runtime_bridge, "get_capability_packs", return_value=fake_packs):
            # changed_files absent -> matches all enabled PR packs.
            all_names = [m["name"] for m in runtime_bridge.match_packs_for_signal({"kind": "pr-event"})]
            self.assertEqual(all_names, ["gke-change-impact-preflight", "iac-pr-risk-gate", "backup-dr-readiness"])

            # changed_files matches only root main.tf -> preflight + iac-pr-risk-gate (not backup).
            tf_names = [
                m["name"]
                for m in runtime_bridge.match_packs_for_signal({"kind": "pr-event", "changed_files": ["main.tf"]})
            ]
            self.assertEqual(tf_names, ["gke-change-impact-preflight", "iac-pr-risk-gate"])

            # changed_files matches README.md -> only iac-pr-risk-gate.
            md_names = [
                m["name"]
                for m in runtime_bridge.match_packs_for_signal({"kind": "pr-event", "changed_files": ["README.md"]})
            ]
            self.assertEqual(md_names, ["iac-pr-risk-gate"])

            # max_packs cap works.
            capped = runtime_bridge.match_packs_for_signal({"kind": "pr-event"}, max_packs=1)
            self.assertEqual(len(capped), 1)

    def test_github_pr_adapter_preserves_changed_files_and_narrows_builtin_packs(self) -> None:
        from agentic.signals.adapters import load_adapter, normalize_payload

        adapter = load_adapter("github-pr")
        base_payload = {
            "action": "opened",
            "number": 42,
            "repository": {"full_name": "org/infra"},
            "pull_request": {
                "number": 42,
                "title": "Update checkout",
                "body": "Routine tweak",
                "head": {"sha": "abcdef123456", "ref": "feat/checkout", "repo": {"full_name": "org/infra"}},
                "base": {"ref": "main"},
                "user": {"login": "alice", "type": "User"},
                "draft": False,
                "html_url": "https://github.com/org/infra/pull/42",
                "changed_files": 1,
            },
        }
        caps_dir = Path(__file__).resolve().parents[4] / "capabilities"
        sigs = normalize_payload(adapter, {**base_payload, "changed_files": ["clusters/prod/workloads/checkout.yaml"]}, source="github-pr")
        self.assertEqual(sigs[0].get("changed_files"), ["clusters/prod/workloads/checkout.yaml"])
        matched = [m["name"] for m in runtime_bridge.match_packs_for_signal(sigs[0], builtin_dir=caps_dir)]
        self.assertEqual(matched, ["iac-pr-risk-gate"])

        sigs_absent = normalize_payload(adapter, base_payload, source="github-pr")
        self.assertNotIn("changed_files", sigs_absent[0])

    def test_last_run_at_with_and_without_shard_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            self.assertIsNone(runtime_bridge.last_run_at(db_path, "storage-csi-guard"))
            self.assertFalse((Path(tmp) / "outcome_ledger.db").exists())

            r1 = _sample_outcome("lr-1")
            r1["timestamp"] = "2026-12-20T01:00:00Z"
            r1["scope"]["cohort"] = "shard-0"
            r2 = _sample_outcome("lr-2")
            r2["timestamp"] = "2026-12-20T02:00:00Z"
            r2["scope"]["cohort"] = "shard-1"
            runtime_bridge.value_record(db_path, r1)
            runtime_bridge.value_record(db_path, r2)

            self.assertEqual(runtime_bridge.last_run_at(db_path, "storage-csi-guard"), "2026-12-20T02:00:00Z")
            self.assertEqual(runtime_bridge.last_run_at(db_path, "storage-csi-guard", shard_key="shard-0"), "2026-12-20T01:00:00Z")
            self.assertEqual(runtime_bridge.last_run_at(db_path, "storage-csi-guard", shard_key="shard-1"), "2026-12-20T02:00:00Z")
            self.assertIsNone(runtime_bridge.last_run_at(db_path, "storage-csi-guard", shard_key="shard-9"))
            self.assertIsNone(runtime_bridge.last_run_at(db_path, "unknown-cap"))

    def test_ingest_signal_enforces_per_source_auth_and_snapshot_runner(self) -> None:
        import hashlib
        import hmac
        from agentic.signals.recorder import CommandResult

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            cfg_path = Path(tmp) / "signals.yaml"
            cfg_path.write_text(
                yaml.safe_dump(
                    {
                        "sources": {
                            "gh": {
                                "adapter": "github-pr",
                                "auth": {
                                    "mode": "hmac-sha256",
                                    "header": "X-Hub-Signature-256",
                                    "prefix": "sha256=",
                                    "hmac_signing_key_env": "TEST_BRIDGE_GH_SECRET",
                                },
                            },
                            "k8s-event": {"adapter": "k8s-event"},
                            "pubsub": {"adapter": "pubsub"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            pr_payload = {
                "action": "opened",
                "number": 1,
                "repository": {"full_name": "acme/repo"},
                "pull_request": {
                    "number": 1,
                    "title": "Test",
                    "head": {"ref": "feat/x", "sha": "abc123", "repo": {"full_name": "acme/repo"}},
                },
            }
            raw = json.dumps(pr_payload).encode("utf-8")

            # Unset secret env fails closed with 403.
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TEST_BRIDGE_GH_SECRET", None)
                with self.assertRaises(runtime_bridge.SignalAuthError) as cm_env:
                    runtime_bridge.ingest_signal(db_path, "gh", pr_payload, config_path=cfg_path)
                self.assertEqual(cm_env.exception.status_code, 403)

            with mock.patch.dict(os.environ, {"TEST_BRIDGE_GH_SECRET": "top-secret"}, clear=False):
                # Missing raw_body / missing headers -> 401.
                with self.assertRaises(runtime_bridge.SignalAuthError) as cm_raw:
                    runtime_bridge.ingest_signal(db_path, "gh", pr_payload, config_path=cfg_path, headers={})
                self.assertEqual(cm_raw.exception.status_code, 401)
                with self.assertRaises(runtime_bridge.SignalAuthError) as cm_hdr:
                    runtime_bridge.ingest_signal(db_path, "gh", pr_payload, config_path=cfg_path, raw_body=raw)
                self.assertEqual(cm_hdr.exception.status_code, 401)
                # Non-ASCII signature -> 401 (no TypeError).
                with self.assertRaises(runtime_bridge.SignalAuthError) as cm_na:
                    runtime_bridge.ingest_signal(
                        db_path, "gh", pr_payload, config_path=cfg_path, headers={"X-Hub-Signature-256": "sha256=caf\xe9"}, raw_body=raw
                    )
                self.assertEqual(cm_na.exception.status_code, 401)
                # Valid signature passes.
                sig = hmac.new(b"top-secret", raw, hashlib.sha256).hexdigest()
                res, _, _ = runtime_bridge.ingest_signal(
                    db_path, "gh", pr_payload, config_path=cfg_path, headers={"X-Hub-Signature-256": f"sha256={sig}"}, raw_body=raw
                )
                self.assertEqual(res[0]["decision"], "dispatch")

            # Supplying command_runner auto-enables capture_live and persists into <db_dir>/snapshots.
            seen_cmds: list[list[str]] = []

            def fake_runner(argv: list[str], _timeout: float) -> CommandResult:
                seen_cmds.append(argv)
                return CommandResult(0, b'{"kind":"Node"}', b"")

            node_ev = {
                "kind": "k8s-event",
                "reason": "NodeNotReady",
                "kind_of_object": "Node",
                "name": "gke-node-9",
                "uid": "uid-9",
                "message": "not ready",
            }
            res_ev, _, _ = runtime_bridge.ingest_signal(
                db_path, "k8s-event", node_ev, config_path=cfg_path, command_runner=fake_runner
            )
            snap_ref = res_ev[0]["signal"]["snapshot_ref"]
            self.assertTrue(snap_ref.startswith(str(Path(tmp) / "snapshots")))
            self.assertTrue(Path(snap_ref).is_file())
            self.assertTrue(any("node/gke-node-9" in cmd for cmd in seen_cmds))

            # Explicit capture_live=False suppresses capture even when runner is registered.
            runtime_bridge.set_default_snapshot_runner(fake_runner)
            self.assertTrue(runtime_bridge.should_capture_live(db_path, "k8s-event", config_path=cfg_path)[0])
            before = len(seen_cmds)
            runtime_bridge.ingest_signal(
                db_path, "k8s-event", {**node_ev, "uid": "uid-10"}, config_path=cfg_path, capture_live=False
            )
            self.assertEqual(len(seen_cmds), before)

    def test_signal_runtime_cache_eviction_and_storm_reuse_on_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            cfg_path = Path(tmp) / "signals.yaml"
            with (
                mock.patch.dict(os.environ, {runtime_bridge.SIGNALS_CONFIG_FILE_ENV: ""}),
                mock.patch.object(runtime_bridge, "DEFAULT_SIGNALS_CONFIG_PATH", str(cfg_path)),
            ):
                _, p1 = runtime_bridge.get_signal_runtime(db_path)
                cfg_path.write_text(yaml.safe_dump({"default_budget_per_hour": 10}), encoding="utf-8")
                _, p2 = runtime_bridge.get_signal_runtime(db_path)
                self.assertEqual(len(runtime_bridge._SIGNAL_CACHE), 1)
                self.assertIs(p1.storm, p2.storm)
                self.assertEqual(p2.storm.config.budget_per_hour, 10)
                # Update mtime.
                st = cfg_path.stat()
                cfg_path.write_text(yaml.safe_dump({"default_budget_per_hour": 25}), encoding="utf-8")
                os.utime(cfg_path, (st.st_atime + 10, st.st_mtime + 10))
                _, p3 = runtime_bridge.get_signal_runtime(db_path)
                self.assertEqual(len(runtime_bridge._SIGNAL_CACHE), 1)
                self.assertIs(p2.storm, p3.storm)
                self.assertEqual(p3.storm.config.budget_per_hour, 25)
                # Delete config file.
                cfg_path.unlink()
                _, p4 = runtime_bridge.get_signal_runtime(db_path)
                self.assertEqual(len(runtime_bridge._SIGNAL_CACHE), 1)
                self.assertIs(p3.storm, p4.storm)
                # Old processor reference still works because StormController stayed open.
                self.assertIsInstance(p1.storm.stats(), dict)

    def test_glob_linear_time_and_event_specificity_and_namespaces(self) -> None:
        import time
        from types import SimpleNamespace

        # 500 slash-heavy paths against **/*backup*/** must complete rapidly without backtracking.
        paths = ["a/" * 250 + "file.yaml" for _ in range(500)]
        matcher = runtime_bridge._compile_glob_pattern("**/*backup*/**")
        t0 = time.perf_counter()
        self.assertFalse(any(matcher.match(p) for p in paths))
        self.assertLess(time.perf_counter() - t0, 0.05)
        self.assertTrue(matcher.match("a/my-backup/file.yaml"))
        self.assertFalse(matcher.match("a/my-backup"))
        self.assertTrue(runtime_bridge._compile_glob_pattern("**/**/**").match("README.md"))

        fake_packs = {
            "a-wildcard": SimpleNamespace(
                name="a-wildcard",
                source="builtin",
                data={"title": "W", "kind": "responder", "risk_tier": "low", "skill": "s1", "triggers": {"events": [{"kind": "k8s-event"}]}},
            ),
            "z-regex": SimpleNamespace(
                name="z-regex",
                source="builtin",
                data={"title": "R", "kind": "responder", "risk_tier": "low", "skill": "s2", "triggers": {"events": [{"kind": "k8s-event", "reason_regex": "Kernel.*"}]}},
            ),
            "z-ns": SimpleNamespace(
                name="z-ns",
                source="builtin",
                data={"title": "N", "kind": "audit", "risk_tier": "low", "skill": "s3", "triggers": {"events": [{"kind": "k8s-event", "namespaces": ["kube-system"]}]}},
            ),
        }
        with mock.patch.object(runtime_bridge, "get_capability_packs", return_value=fake_packs):
            # Missing namespace must not match z-ns; z-regex sorts ahead of a-wildcard.
            m_no_ns = [
                m["name"]
                for m in runtime_bridge.match_packs_for_signal({"kind": "k8s-event", "reason": "KernelDeadlock", "state": "firing", "target": {}})
            ]
            self.assertEqual(m_no_ns, ["z-regex", "a-wildcard"])
            # kube-system matches z-ns and sorts ahead of wildcard.
            m_ks = [
                m["name"]
                for m in runtime_bridge.match_packs_for_signal(
                    {"kind": "k8s-event", "reason": "KernelDeadlock", "state": "firing", "target": {"namespace": "kube-system"}}
                )
            ]
            self.assertEqual(m_ks, ["z-ns", "z-regex", "a-wildcard"])
            # Other namespace does not match z-ns.
            m_app = [
                m["name"]
                for m in runtime_bridge.match_packs_for_signal(
                    {"kind": "k8s-event", "reason": "Other", "state": "firing", "target": {"namespace": "app"}}
                )
            ]
            self.assertEqual(m_app, ["a-wildcard"])

        self.assertEqual(
            len(runtime_bridge.correlation_escalation_entries([
                {"decision": "folded", "correlation_escalated": True, "parent_episode_key": "p1"},
                {"decision": "folded", "parent_episode_key": "p1"},
            ])),
            1,
        )

    def test_ledger_delegation_atomic_rollup_migration_and_host_cost(self) -> None:
        from datetime import timedelta
        from agentic.ledger import aggregator, store as ledger_store

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "session_kv.db"
            # Delegation of resolve_ledger_db_path honors AGENTIC_SHARED_DB / AGENTIC_ISOLATE_DBS.
            self.assertEqual(
                runtime_bridge.resolve_ledger_db_path(base),
                ledger_store.resolve_ledger_db_path(base),
            )
            with mock.patch.dict(os.environ, {"AGENTIC_SHARED_DB": "1"}):
                self.assertEqual(runtime_bridge.resolve_ledger_db_path(base), base.resolve())

            # default_host_monthly_usd rejects non-finite / negative / out-of-range values.
            for bad in ("inf", "-inf", "nan", "-5", "1e20", "not-a-num", ""):
                with mock.patch.dict(os.environ, {runtime_bridge.LEDGER_HOST_MONTHLY_USD_ENV: bad}):
                    self.assertEqual(
                        runtime_bridge.default_host_monthly_usd(),
                        aggregator.default_host_monthly_usd(),
                    )
            with mock.patch.dict(os.environ, {runtime_bridge.LEDGER_HOST_MONTHLY_USD_ENV: "42.5"}):
                self.assertEqual(runtime_bridge.default_host_monthly_usd(), 42.5)

            # Seed legacy session_kv.db with an old verified run, prune it so only rollups remain,
            # then open through runtime_bridge and confirm the pruned rollup survives migration.
            legacy = OutcomeStore(base)
            old_run = _sample_outcome("old-pruned-1", verified=300.0, modeled=0.0)
            old_run["timestamp"] = (datetime.now(timezone.utc) - timedelta(days=120)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            legacy.record(old_run)
            pruned = legacy.prune_old_runs(retention_days=90)
            self.assertEqual(pruned["runs_deleted"], 1)
            legacy.close()

            runtime_bridge.reset_caches()
            summary = runtime_bridge.value_summary(base, days=365, host_monthly_usd=0.0)
            self.assertEqual(summary["totals"]["runs_total"], 1)
            self.assertEqual(summary["totals"]["verified_monthly_usd"], 300.0)

    def test_ledger_pack_filter_evidence_untrusted_sync_and_cost(self) -> None:
        from agentic.ledger import schema as ledger_schema

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            r1 = _sample_outcome("run-a", verified=0.0, modeled=100.0)
            r1["capability"] = "pack-alpha"
            r1["session_id"] = "sess-shared"
            r1["token_usage"]["cost_usd"] = 0.0
            r1["pr"]["number"] = 101

            r2 = _sample_outcome("run-b", verified=0.0, modeled=200.0)
            r2["capability"] = "pack-beta"
            r2["session_id"] = "sess-shared"
            r2["token_usage"]["cost_usd"] = 0.0
            r2["pr"]["number"] = 102

            # Untrusted rejects verified status or verified_monthly_usd > 0.
            bad_verified = _sample_outcome("run-bad", verified=50.0)
            with self.assertRaises(ledger_schema.ValidationError):
                runtime_bridge.value_record(db_path, bad_verified, untrusted=True)
            bad_status = _sample_outcome("run-bad2", verified=0.0)
            bad_status["status"] = "verified"
            with self.assertRaises(ledger_schema.ValidationError):
                runtime_bridge.value_record(db_path, bad_status, untrusted=True)
            bad_flag = _sample_outcome("run-bad3", verified=10.0)
            with self.assertRaises(ledger_schema.ValidationError):
                runtime_bridge.value_record(db_path, bad_flag, allow_verified=False)

            runtime_bridge.value_record(db_path, r1, untrusted=True)
            runtime_bridge.value_record(db_path, r2, untrusted=True)

            # Untrusted rejects conflicting overwrite (status / session_id / receipts).
            r1_conflict = copy.deepcopy(r1)
            r1_conflict["session_id"] = "sess-other"
            with self.assertRaises(ledger_schema.ValidationError):
                runtime_bridge.value_record(db_path, r1_conflict, untrusted=True)

            # Pack filter separates cache entries and filters exports.
            s_all = runtime_bridge.value_summary(db_path, days=30, host_monthly_usd=0.0)
            s_alpha = runtime_bridge.value_summary(db_path, days=30, host_monthly_usd=0.0, pack="pack-alpha")
            s_beta = runtime_bridge.value_summary(db_path, days=30, host_monthly_usd=0.0, pack="pack-beta")
            self.assertEqual(s_all["totals"]["runs_total"], 2)
            self.assertEqual(s_alpha["totals"]["runs_total"], 1)
            self.assertEqual(s_beta["totals"]["runs_total"], 1)
            _, csv_alpha = runtime_bridge.value_export(db_path, "csv", days=30, pack="pack-alpha")
            self.assertIn("pack-alpha", csv_alpha)
            self.assertNotIn("pack-beta", csv_alpha)
            with self.assertRaises(ledger_schema.ValidationError):
                runtime_bridge.value_summary(db_path, days=30, pack="../escape")
            with self.assertRaises(ledger_schema.ValidationError):
                runtime_bridge.value_summary(db_path, days=30, host_monthly_usd=float("inf"))

            # Evidence format and run_id validation.
            with self.assertRaises(ledger_schema.ValidationError):
                runtime_bridge.value_evidence(db_path, "run-a", fmt="xml")
            with self.assertRaises(ledger_schema.ValidationError):
                runtime_bridge.value_evidence(db_path, "..", fmt="json")
            ev_media, ev_md = runtime_bridge.value_evidence(db_path, "run-a", fmt="md") or ("", "")
            self.assertIn("markdown", ev_media)
            self.assertIn("run-a", ev_md)

            # value_sync_pr_outcome promotes PR and invalidates cache.
            sync_res = runtime_bridge.value_sync_pr_outcome(
                db_path,
                "acme/gitops",
                101,
                "merged",
                status="verified",
                verified_monthly_usd=100.0,
            )
            self.assertEqual(sync_res["updated"], 1)
            s_after_sync = runtime_bridge.value_summary(db_path, days=30, host_monthly_usd=0.0, pack="pack-alpha")
            self.assertEqual(s_after_sync["totals"]["verified_monthly_usd"], 100.0)

            # value_update_token_cost splits across session runs and invalidates cache.
            cost_res = runtime_bridge.value_update_token_cost(
                db_path, "sess-shared", 1.50, input_tokens=2000, output_tokens=500, model="gemini-pro"
            )
            self.assertEqual(cost_res["updated"], 2)
            s_after_cost = runtime_bridge.value_summary(db_path, days=30, host_monthly_usd=0.0)
            self.assertAlmostEqual(s_after_cost["totals"]["llm_cost_usd"], 1.50, places=4)
            self.assertEqual(s_after_cost["totals"]["runs_with_cost"], 2)

            # reconcile_session_token_cost reads positive cost from OTel spans, ignores $0.
            r3 = _sample_outcome("run-otel", verified=0.0, modeled=10.0)
            r3["session_id"] = "sess-otel-1"
            r3["token_usage"]["cost_usd"] = 0.0
            runtime_bridge.value_record(db_path, r3, untrusted=True)
            data_root = Path(tmp) / "data"
            data_root.mkdir()
            otel_db = data_root / "hermes_otel_live.db"
            with closing(sqlite3.connect(otel_db)) as conn:
                conn.execute("CREATE TABLE events (kind TEXT, data TEXT)")
                conn.execute(
                    "INSERT INTO events VALUES (?, ?)",
                    (
                        "span",
                        json.dumps({
                            "name": "api.gemini-2.5",
                            "attributes": {"session.id": "sess-otel-1", "gen_ai.usage.cost": 0.0},
                        }),
                    ),
                )
                conn.commit()
            self.assertIsNone(
                runtime_bridge.reconcile_session_token_cost(db_path, "sess-otel-1", data_root=data_root)
            )
            with closing(sqlite3.connect(otel_db)) as conn:
                conn.execute(
                    "INSERT INTO events VALUES (?, ?)",
                    (
                        "span",
                        json.dumps({
                            "name": "api.gemini-2.5",
                            "attributes": {
                                "session.id": "sess-otel-1",
                                "gen_ai.usage.cost": 0.42,
                                "gen_ai.usage.input_tokens": 500,
                                "gen_ai.usage.output_tokens": 120,
                            },
                        }),
                    ),
                )
                conn.commit()
            rec_res = runtime_bridge.reconcile_session_token_cost(db_path, "sess-otel-1", data_root=data_root)
            self.assertIsNotNone(rec_res)
            self.assertEqual((rec_res or {})["updated"], 1)

    def test_capture_snapshot_only_signal_skips_storm_db(self) -> None:
        from agentic.signals.recorder import CommandResult

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            cfg_path = Path(tmp) / "signals.yaml"
            # Even when signals.yaml only configures alertmanager, k8s-event snapshot-only succeeds.
            cfg_path.write_text(yaml.safe_dump({"sources": {"alertmanager": {"adapter": "alertmanager"}}}), encoding="utf-8")
            runtime_bridge.set_default_snapshot_runner(
                lambda _argv, _timeout: CommandResult(0, b'{"kind":"Node"}', b"")
            )
            sig, snap = runtime_bridge.capture_snapshot_only_signal(
                db_path,
                "k8s-event",
                {
                    "kind": "k8s-event",
                    "reason": "NodeNotReady",
                    "kind_of_object": "Node",
                    "name": "gke-node-snap",
                    "uid": "uid-snap-only",
                },
                config_path=cfg_path,
            )
            self.assertIsNotNone(sig)
            self.assertIsNotNone(snap)
            self.assertTrue((sig or {}).get("snapshot_ref"))
            self.assertEqual(runtime_bridge.signal_stats(db_path, config_path=cfg_path)["stats"]["active_episodes"], 0)


if __name__ == "__main__":
    unittest.main()
