"""Offline unit and integration tests for agentic.signals (Primitive P1)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import yaml
from agentic.signals.adapters import (
    AdapterError,
    list_adapters,
    load_adapter,
    normalize_payload,
    select_snapshot_spec,
)
from agentic.signals.cli import main as cli_main
from agentic.signals.recorder import (
    CommandResult,
    SnapshotError,
    capture_snapshot,
    list_snapshots,
    validate_command,
)
from agentic.signals.routing import resolve_owner
from agentic.signals.schema import (
    DECISION_DEDUPED,
    DECISION_DISPATCH,
    DECISION_FILTERED,
    DECISION_FOLDED,
    DECISION_RATE_LIMITED,
    DECISION_RESOLVED_UPDATE,
    EXIT_INVALID_INPUT,
    EXIT_OK,
    MAX_EXCERPT_LEN,
    MAX_TITLE_LEN,
    SIGNAL_SCHEMA,
    SNAPSHOT_SCHEMA,
    build_trigger_envelope,
    validate_signal,
    validate_snapshot,
)
from agentic.signals.server import (
    SignalProcessor,
    create_server,
    load_server_config,
    verify_request_auth,
)
from agentic.signals.storm import StormConfig, StormController

TASK_PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
TASK_PARAM_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
IDEMPOTENCY_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+$")
DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _http_request(
    url: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict[str, object]]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, dict(resp.headers.items()), json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, dict(exc.headers.items()), json.loads(raw)


class AdapterTests(unittest.TestCase):
    """Declarative adapter loading and normalization across all 9 built-in adapters."""

    def test_list_adapters_contains_all_builtin(self) -> None:
        names = {entry["name"] for entry in list_adapters()}
        expected = {
            "cloud-monitoring",
            "alertmanager",
            "grafana",
            "datadog",
            "pagerduty",
            "generic",
            "pubsub",
            "k8s-event",
            "drift",
            "github-pr",
            "gitlab-mr",
        }
        self.assertEqual(names, expected)

    def test_load_adapter_rejects_traversal_and_unknown(self) -> None:
        with self.assertRaises(AdapterError):
            load_adapter("../etc/passwd")
        with self.assertRaises(AdapterError):
            load_adapter("does-not-exist")

    def test_cloud_monitoring_open_and_closed(self) -> None:
        adapter = load_adapter("cloud-monitoring")
        payload = {
            "version": "1.2",
            "incident": {
                "incident_id": "0.op234",
                "scoping_project_id": "example-proj",
                "resource": {
                    "type": "k8s_pod",
                    "labels": {
                        "project_id": "example-proj",
                        "location": "us-central1",
                        "cluster_name": "prod-a",
                        "namespace_name": "payments",
                        "pod_name": "checkout-7f9b",
                    },
                },
                "metadata": {
                    "system_labels": {"top_level_controller_name": "checkout"},
                    "user_labels": {"team": "payments"},
                },
                "policy_name": "Pod CPU High",
                "condition_name": "CPU > 90%",
                "url": "https://console.example/monitoring/alerting/incidents/0.op234",
                "summary": "Pod checkout-7f9b CPU usage exceeded 90%\x1b[31m!\x1b[0m",
                "state": "open",
                "severity": "Critical",
                "started_at": 1700000000,
            },
        }
        signals = normalize_payload(adapter, payload, source="gcm")
        self.assertEqual(len(signals), 1)
        sig = signals[0]
        self.assertEqual(validate_signal(sig), [])
        self.assertEqual(sig["schema"], SIGNAL_SCHEMA)
        self.assertEqual(sig["adapter"], "cloud-monitoring")
        self.assertEqual(sig["state"], "firing")
        self.assertEqual(sig["severity"], "critical")
        self.assertEqual(sig["dedupe_id"], "0.op234")
        self.assertEqual(sig["target"]["cluster"], "prod-a")
        self.assertEqual(sig["target"]["workload"], "checkout")
        self.assertEqual(sig["fold_key"], "prod-a/payments/checkout")
        self.assertNotIn("\x1b", sig["summary"])
        self.assertEqual(sig["started_at"], "2023-11-14T22:13:20Z")
        self.assertEqual(select_snapshot_spec(adapter, sig), "pod-failure")

        payload["incident"]["state"] = "closed"
        closed = normalize_payload(adapter, payload, source="gcm")[0]
        self.assertEqual(closed["state"], "resolved")
        self.assertEqual(closed["episode_key"], sig["episode_key"])

    def test_alertmanager_fan_out_and_group_mode(self) -> None:
        adapter = load_adapter("alertmanager")
        payload = {
            "version": "4",
            "groupKey": "{}:{namespace=\"kube-system\"}",
            "status": "firing",
            "receiver": "platform",
            "commonLabels": {"cluster": "prod-a", "namespace": "kube-system"},
            "commonAnnotations": {},
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubePodCrashLooping",
                        "severity": "critical",
                        "pod": "coredns-1",
                        "app.kubernetes.io/name": "coredns",
                    },
                    "annotations": {"summary": "coredns-1 crashing"},
                    "startsAt": "2026-12-19T00:00:00Z",
                    "fingerprint": "fp1",
                },
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubePodNotReady",
                        "severity": "warning",
                        "pod": "coredns-2",
                        "deployment": "coredns",
                    },
                    "annotations": {"summary": "coredns-2 not ready"},
                    "startsAt": "2026-12-19T00:01:00Z",
                    "fingerprint": "fp2",
                },
            ],
        }
        fanned = normalize_payload(adapter, payload, source="am")
        self.assertEqual(len(fanned), 2)
        self.assertEqual(fanned[0]["target"]["workload"], "coredns")
        self.assertEqual(fanned[0]["severity"], "critical")
        self.assertEqual(fanned[1]["severity"], "warning")
        self.assertEqual(fanned[0]["dedupe_id"], "fp1")
        self.assertEqual(fanned[1]["dedupe_id"], "fp2")

        grouped = normalize_payload(adapter, payload, source="am", fan_out_mode="group")
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]["labels"]["grouped_count"], "2")
        self.assertIn("coredns-1 crashing", grouped[0]["summary"])
        self.assertIn("coredns-2 not ready", grouped[0]["summary"])

    def test_grafana_datadog_pagerduty_generic(self) -> None:
        graf = normalize_payload(
            load_adapter("grafana"),
            {
                "status": "firing",
                "state": "alerting",
                "orgId": 1,
                "alerts": [
                    {
                        "status": "firing",
                        "labels": {"alertname": "HighLatency", "severity": "p2", "cluster": "c1", "namespace": "api"},
                        "annotations": {"summary": "p99 > 500ms"},
                        "fingerprint": "g-fp-1",
                        "startsAt": "2026-12-19T01:00:00Z",
                        "panelURL": "https://grafana.example/d/abc?viewPanel=2",
                    }
                ],
            },
            source="grafana",
        )[0]
        self.assertEqual(graf["severity"], "warning")
        self.assertEqual(graf["state"], "firing")
        self.assertEqual(graf["external"]["url"], "https://grafana.example/d/abc?viewPanel=2")

        dd = normalize_payload(
            load_adapter("datadog"),
            {
                "id": "dd-99",
                "alert_id": "mon-42",
                "alert_scope": "kube_namespace:billing",
                "alert_title": "OOM risk",
                "alert_transition": "Triggered",
                "alert_type": "error",
                "date": 1700000000000,
                "tags": "kube_cluster_name:prod-b,kube_namespace:billing,kube_deployment:ledger,team:finops",
                "text_only_msg": "memory > 95%",
                "link": "https://datadog.example/event/99",
            },
            source="datadog",
        )[0]
        self.assertEqual(dd["state"], "firing")
        self.assertEqual(dd["severity"], "critical")
        self.assertEqual(dd["target"]["cluster"], "prod-b")
        self.assertEqual(dd["target"]["namespace"], "billing")
        self.assertEqual(dd["target"]["workload"], "ledger")
        self.assertEqual(dd["labels"]["team"], "finops")

        dd_recovered = normalize_payload(
            load_adapter("datadog"),
            {
                "alert_id": "mon-42",
                "alert_scope": "kube_namespace:billing",
                "alert_transition": "Recovered",
                "tags": ["severity:warning", "kube_cluster_name:prod-b"],
            },
            source="datadog",
        )[0]
        self.assertEqual(dd_recovered["state"], "resolved")
        self.assertEqual(dd_recovered["severity"], "warning")
        self.assertEqual(dd_recovered["episode_key"], dd["episode_key"])

        pd = normalize_payload(
            load_adapter("pagerduty"),
            {
                "event": {
                    "id": "ev-1",
                    "event_type": "incident.triggered",
                    "occurred_at": "2026-12-19T02:00:00Z",
                    "data": {
                        "id": "PINC123",
                        "title": "API outage",
                        "urgency": "high",
                        "priority": {"summary": "P1"},
                        "html_url": "https://pagerduty.example/incidents/PINC123",
                        "service": {"id": "PSVC1", "summary": "gateway"},
                        "body": {"details": {"cluster": "prod-a", "namespace": "edge", "message": "5xx spike"}},
                    },
                }
            },
            source="pagerduty",
        )[0]
        self.assertEqual(pd["severity"], "critical")
        self.assertEqual(pd["dedupe_id"], "PINC123")
        self.assertEqual(pd["summary"], "5xx spike")
        self.assertEqual(pd["target"]["cluster"], "prod-a")

        gen = normalize_payload(
            load_adapter("generic"),
            {
                "id": "g-1",
                "title": "x" * (MAX_TITLE_LEN + 100),
                "message": "m" * (MAX_EXCERPT_LEN + 100),
                "severity": "warn",
                "status": "open",
            },
            source="custom",
        )[0]
        self.assertEqual(len(gen["title"]), MAX_TITLE_LEN)
        self.assertEqual(len(gen["untrusted_excerpt"]), MAX_EXCERPT_LEN)
        self.assertEqual(gen["severity"], "warning")
        self.assertEqual(gen["state"], "firing")

    def test_pubsub_k8s_event_and_drift_adapters(self) -> None:
        inner = {"title": "From PubSub", "severity": "critical", "cluster": "prod-a"}
        encoded = base64.b64encode(json.dumps(inner).encode("utf-8")).decode("ascii")
        ps = normalize_payload(
            load_adapter("pubsub"),
            {
                "message": {
                    "data": encoded,
                    "messageId": "msg-123",
                    "publishTime": "2026-12-19T03:00:00Z",
                    "attributes": {"env": "prod"},
                },
                "subscription": "projects/p/subscriptions/s",
            },
            source="pubsub",
        )[0]
        self.assertEqual(ps["adapter"], "pubsub")
        self.assertEqual(ps["dedupe_id"], "msg-123")
        self.assertEqual(ps["labels"]["env"], "prod")
        self.assertEqual(ps["started_at"], "2026-12-19T03:00:00Z")

        # Delegated pubsub unwrap into k8s-event
        k8s_inner = {
            "kind": "k8s-event",
            "reason": "NodeNotReady",
            "namespace": "",
            "kind_of_object": "Node",
            "name": "node-1",
            "uid": "uid-node-1",
            "message": "Node node-1 status is now: NodeNotReady",
            "first_seen": "2026-12-19T03:05:00Z",
            "cluster": "prod-a",
            "context": {"node": "node-1", "controller_ref": ""},
            "type": "Warning",
        }
        ps_delegated = normalize_payload(
            load_adapter("pubsub"),
            {
                "message": {
                    "data": base64.b64encode(json.dumps(k8s_inner).encode("utf-8")).decode("ascii"),
                    "attributes": {"adapter": "k8s-event"},
                }
            },
            source="events",
        )[0]
        self.assertEqual(ps_delegated["adapter"], "k8s-event")
        self.assertEqual(ps_delegated["kind"], "k8s-event")
        self.assertEqual(ps_delegated["severity"], "critical")
        self.assertEqual(
            select_snapshot_spec(load_adapter("k8s-event"), ps_delegated),
            "node-failure",
        )

        # Raw core/v1 Normal event maps to state=info
        raw_normal = normalize_payload(
            load_adapter("k8s-event"),
            {
                "kind": "Event",
                "type": "Normal",
                "reason": "Scheduled",
                "message": "Assigned pod",
                "metadata": {"uid": "ev-uid-2", "namespace": "default"},
                "involvedObject": {"kind": "Pod", "name": "web-1", "uid": "pod-uid-2"},
            },
            source="events",
        )[0]
        self.assertEqual(raw_normal["state"], "info")

        # Drift payload (firing and reconciled)
        drift_adapter = load_adapter("drift")
        drift_firing = normalize_payload(
            drift_adapter,
            {
                "kind": "gitops-drift",
                "summary": "ada@example.com patched default/deployments/api on cluster prod-a",
                "cluster": "prod-a",
                "project": "example-proj",
                "location": "us-central1",
                "principal": "ada@example.com",
                "verb": "patch",
                "method_name": "io.k8s.apps.v1.deployments.patch",
                "timestamp": "2026-12-19T04:00:00Z",
                "insert_id": "ins-1",
                "resource": {"namespace": "default", "resource": "deployments", "name": "api"},
                "join": "enriched",
                "reconciled": False,
                "coalesced_count": 3,
            },
            source="drift",
        )[0]
        self.assertEqual(drift_firing["kind"], "drift")
        self.assertEqual(drift_firing["state"], "firing")
        self.assertEqual(drift_firing["severity"], "warning")
        self.assertEqual(drift_firing["labels"]["coalesced_count"], "3")
        self.assertEqual(select_snapshot_spec(drift_adapter, drift_firing), "drift-default")

        drift_resolved = normalize_payload(
            drift_adapter,
            {
                "insert_id": "ins-1",
                "reconciled": True,
                "reconciled_by": "argocd",
                "verb": "patch",
                "cluster": "prod-a",
                "resource": {"namespace": "default", "resource": "deployments", "name": "api"},
            },
            source="drift",
        )[0]
        self.assertEqual(drift_resolved["state"], "resolved")
        self.assertEqual(drift_resolved["episode_key"], drift_firing["episode_key"])


class RoutingTests(unittest.TestCase):
    """Ownership resolution precedence: annotation -> label -> CODEOWNERS -> default -> none."""

    def test_precedence_and_codeowners_last_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "CODEOWNERS").write_text(
                "# comment\n"
                "* @acme/platform\n"
                "namespaces/payments/ @acme/payments ada@example.com\n"
                "namespaces/payments/ledger @acme/ledger\n",
                encoding="utf-8",
            )
            routing_cfg = {
                "default": {"team": "sre", "channel": "#sre-alerts", "contacts": ["@acme/sre"]},
                "teams": {"acme/ledger": {"channel": "#ledger-ops"}},
                "routes": [
                    {
                        "match": {"kind": "drift"},
                        "owner": {"team": "gitops", "channel": "#gitops"},
                    }
                ],
            }
            base = {
                "kind": "alert",
                "source": "am",
                "adapter": "alertmanager",
                "severity": "warning",
                "reason": "Test",
                "target": {"cluster": "prod-a", "namespace": "payments", "workload": "ledger"},
                "labels": {"team": "label-team"},
                "annotations": {"owner": "ann-team", "channel": "#ann"},
            }
            self.assertEqual(
                resolve_owner(base, repo_dir=repo, routing_config=routing_cfg)["source"],
                "annotation",
            )
            base["annotations"] = {}
            self.assertEqual(
                resolve_owner(base, repo_dir=repo, routing_config=routing_cfg)["source"],
                "label",
            )
            base["labels"] = {}
            co_owner = resolve_owner(base, repo_dir=repo, routing_config=routing_cfg)
            self.assertEqual(co_owner["source"], "codeowners")
            self.assertEqual(co_owner["team"], "acme/ledger")
            self.assertEqual(co_owner["channel"], "#ledger-ops")

            base["kind"] = "drift"
            route_owner = resolve_owner(base, repo_dir=None, routing_config=routing_cfg)
            self.assertEqual(route_owner["source"], "default")
            self.assertEqual(route_owner["team"], "gitops")

            base["kind"] = "alert"
            default_owner = resolve_owner(base, repo_dir=None, routing_config=routing_cfg)
            self.assertEqual(default_owner["source"], "default")
            self.assertEqual(default_owner["team"], "sre")

            self.assertEqual(resolve_owner(base)["source"], "none")


class StormControlTests(unittest.TestCase):
    """Persisted dedup, resolved update, critical-only fold, budget cap, platform filter."""

    def _sig(
        self,
        dedupe_id: str,
        *,
        state: str = "firing",
        severity: str = "warning",
        source: str = "am",
        cluster: str = "prod-a",
        namespace: str = "payments",
        workload: str = "api",
        owner_team: str = "",
        owner_source: str = "none",
    ) -> dict[str, object]:
        sig = normalize_payload(
            load_adapter("generic"),
            {
                "id": dedupe_id,
                "state": state,
                "severity": severity,
                "title": f"alert {dedupe_id}",
                "cluster": cluster,
                "namespace": namespace,
                "workload": workload,
            },
            source=source,
        )[0]
        sig["owner"] = {
            "team": owner_team,
            "channel": "",
            "contacts": [owner_team] if owner_team else [],
            "source": owner_source,
        }
        return sig

    def test_dedup_persists_across_reopen_and_resolves(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s1 = StormController(tmp, StormConfig(dedup_window_seconds=600, fold_window_seconds=600))
            t0 = 1_700_000_000.0
            d1 = s1.evaluate(self._sig("ep-1"), now=t0)
            self.assertEqual(d1.decision, DECISION_DISPATCH)
            s1.close()

            s2 = StormController(tmp, StormConfig(dedup_window_seconds=600, fold_window_seconds=600))
            d2 = s2.evaluate(self._sig("ep-1"), now=t0 + 60)
            self.assertEqual(d2.decision, DECISION_DEDUPED)
            self.assertEqual(d2.occurrence_count, 2)

            d3 = s2.evaluate(self._sig("ep-1", state="resolved"), now=t0 + 120)
            self.assertEqual(d3.decision, DECISION_RESOLVED_UPDATE)

            d4 = s2.evaluate(self._sig("ep-1", state="resolved"), now=t0 + 130)
            self.assertEqual(d4.decision, DECISION_DEDUPED)

            # Re-firing after resolved dispatches again
            d5 = s2.evaluate(self._sig("ep-1", state="firing"), now=t0 + 200)
            self.assertEqual(d5.decision, DECISION_DISPATCH)
            s2.close()

    def test_critical_only_folds_into_critical(self) -> None:
        storm = StormController(None, StormConfig(fold_window_seconds=600, budget_per_hour=100))
        t0 = 1_700_000_000.0
        # Warning parent first
        self.assertEqual(storm.evaluate(self._sig("w1", severity="warning"), now=t0).decision, DECISION_DISPATCH)
        # Second warning folds into w1
        self.assertEqual(storm.evaluate(self._sig("w2", severity="warning"), now=t0 + 10).decision, DECISION_FOLDED)
        # Critical MUST NOT fold into warning parent w1
        c1_sig = self._sig("c1", severity="critical")
        crit1 = storm.evaluate(c1_sig, now=t0 + 20)
        self.assertEqual(crit1.decision, DECISION_DISPATCH)
        # Second critical DOES fold into critical parent c1
        crit2 = storm.evaluate(self._sig("c2", severity="critical"), now=t0 + 30)
        self.assertEqual(crit2.decision, DECISION_FOLDED)
        self.assertEqual(crit2.parent_episode_key, c1_sig["episode_key"])
        storm.close()

    def test_hourly_budget_and_platform_only(self) -> None:
        storm = StormController(None, StormConfig(budget_per_hour=2, platform_only=True))
        t0 = 1_700_000_000.0
        # App warning in app namespace -> filtered (does not consume budget)
        app_warn = self._sig("a1", namespace="payments", severity="warning", owner_team="payments", owner_source="label")
        self.assertEqual(storm.evaluate(app_warn, now=t0).decision, DECISION_FILTERED)

        # App-owned critical -> filtered by default
        app_crit = self._sig("a2", namespace="payments", severity="critical", owner_team="payments", owner_source="label")
        self.assertEqual(storm.evaluate(app_crit, now=t0 + 1).decision, DECISION_FILTERED)

        # Platform namespace warning -> dispatched (uses budget 1/2)
        p1 = self._sig("p1", namespace="kube-system", severity="warning", workload="dns")
        self.assertEqual(storm.evaluate(p1, now=t0 + 2).decision, DECISION_DISPATCH)

        # Unowned critical -> dispatched (uses budget 2/2)
        p2 = self._sig("p2", namespace="payments", severity="critical", workload="other")
        self.assertEqual(storm.evaluate(p2, now=t0 + 3).decision, DECISION_DISPATCH)

        # Third distinct platform signal -> rate-limited
        p3 = self._sig("p3", namespace="kube-system", severity="warning", workload="proxy")
        d3 = storm.evaluate(p3, now=t0 + 4)
        self.assertEqual(d3.decision, DECISION_RATE_LIMITED)
        self.assertGreater(d3.retry_after_seconds, 0)

        # After 1 hour, budget replenishes and p3 dispatches (was not cached as deduped)
        self.assertEqual(storm.evaluate(p3, now=t0 + 3610).decision, DECISION_DISPATCH)
        storm.close()

    def test_sqlite_queries_use_indexes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storm = StormController(tmp)
            storm.evaluate(self._sig("idx-1"), now=1_700_000_000.0)
            conn = sqlite3.connect(str(Path(tmp) / "storm_state.db"))
            try:
                plan1 = conn.execute(
                    "EXPLAIN QUERY PLAN SELECT episode_key, severity FROM episodes "
                    "WHERE fold_key = ? AND state = ? AND parent_episode_key = '' AND last_seen >= ?",
                    ("prod-a/payments/api", "firing", 0.0),
                ).fetchall()
                plan2 = conn.execute(
                    "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM source_events WHERE source = ? AND ts > ?",
                    ("am", 0.0),
                ).fetchall()
                self.assertIn("USING", " ".join(str(r) for r in plan1).upper())
                self.assertIn("USING", " ".join(str(r) for r in plan2).upper())
            finally:
                conn.close()
                storm.close()


class RecorderTests(unittest.TestCase):
    """Flight-recorder policy enforcement, truncation, timeout, and digest behavior."""

    def test_list_snapshots(self) -> None:
        names = {entry["name"] for entry in list_snapshots()}
        self.assertEqual(names, {"node-failure", "pod-failure", "alert-default", "drift-default"})

    def test_validate_command_allows_and_refuses(self) -> None:
        allowed = [
            ["kubectl", "--context=ctx-1", "get", "node/n1", "-o", "json"],
            ["kubectl", "get", "-n", "kube-system", "pod/p1", "-o", "json"],
            ["kubectl", "get", "--raw", "/api/v1/nodes?limit=20"],
            ["kubectl", "get", "events", "-A", "-o", "custom-columns=REASON:.reason"],
            ["kubectl", "logs", "-n", "ns", "pod-1", "--tail=50"],
            ["gcloud", "container", "clusters", "describe", "c1", "--region=us-central1"],
            ["gcloud", "logging", "read", "severity>=ERROR", "--limit=20"],
        ]
        for argv in allowed:
            self.assertIsNone(validate_command(argv), f"should allow {argv}")

        refused = [
            ["bash", "-c", "echo hi"],
            ["kubectl", "delete", "pod", "p1"],
            ["kubectl", "apply", "-f", "x.yaml"],
            ["kubectl", "exec", "-n", "ns", "p1", "--", "id"],
            ["kubectl", "get", "secrets", "-n", "ns"],
            ["kubectl", "get", "-n", "ns", "secret/my-cred", "-o", "json"],
            ["kubectl", "get", "--raw", "/api/v1/namespaces/ns/secrets?limit=1"],
            ["kubectl", "get", "--raw", "/api/v1/pods"],
            ["kubectl", "get", "pods", "-A", "-o", "json"],
            ["kubectl", "get", "pods", "-A", "-o", "yaml"],
            ["kubectl", "get", "pods", "-A"],
            ["kubectl", "get", "pods,services", "-n", "ns"],
            ["kubectl", "get", "all", "-n", "ns"],
            ["kubectl", "logs", "-n", "ns", "p1", "--follow"],
            ["kubectl", "get", "pods", "-n", "ns", "-w"],
            ["kubectl", "--kubeconfig=/tmp/k", "get", "nodes"],
            ["kubectl", "--as=system:admin", "get", "nodes"],
            ["gcloud", "auth", "print-access-token"],
            ["gcloud", "logging", "read", "severity>=ERROR"],
            ["gcloud", "container", "clusters", "delete", "c1"],
        ]
        for argv in refused:
            self.assertIsNotNone(validate_command(argv), f"should refuse {argv}")

    def test_capture_snapshot_stubbed_truncation_timeout_and_refusal(self) -> None:
        raw_json = json.dumps({"kind": "Node", "metadata": {"name": "n1"}}).encode("utf-8")
        big_out = b"A" * 500

        def fake_runner(argv: list[str], _timeout: float) -> CommandResult:
            if "describe" in argv:
                return CommandResult(exit_code=0, stdout=big_out, stderr=b"")
            if "events" in argv:
                return CommandResult(exit_code=-1, stdout=b"partial", stderr=b"", timed_out=True)
            return CommandResult(exit_code=0, stdout=raw_json, stderr=b"")

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "snap.json"
            snap = capture_snapshot(
                "node-failure",
                {"node": "n1", "cluster": "prod-a"},
                signal_id="sig-1",
                context="gke_p_l_c",
                max_output_bytes=100,
                output_path=out_file,
                runner=fake_runner,
            )
            self.assertEqual(validate_snapshot(snap), [])
            self.assertEqual(snap["schema"], SNAPSHOT_SCHEMA)
            self.assertTrue(out_file.is_file())
            by_name = {item["name"]: item for item in snap["items"]}
            self.assertEqual(by_name["node-object"]["status"], "ok")
            self.assertEqual(by_name["node-object"]["stdout_sha256"], hashlib.sha256(raw_json).hexdigest())
            self.assertIsInstance(by_name["node-object"]["content"], dict)
            self.assertIn("--context=gke_p_l_c", by_name["node-object"]["command"])
            self.assertEqual(by_name["node-describe"]["status"], "truncated")
            self.assertTrue(by_name["node-describe"]["truncated"])
            self.assertEqual(by_name["node-describe"]["stdout_sha256"], hashlib.sha256(big_out).hexdigest())
            self.assertEqual(by_name["node-events"]["status"], "timeout")
            self.assertEqual(by_name["nodes-summary"]["status"], "skipped")

            # Flag injection in target is skipped safely
            unsafe = capture_snapshot(
                "node-failure",
                {"node": "--all-namespaces"},
                runner=fake_runner,
            )
            self.assertTrue(all(item["status"] == "skipped" for item in unsafe["items"]))

            # Drift snapshot on Secret kind is refused by policy
            secret_drift = capture_snapshot(
                "drift-default",
                {"namespace": "ns", "kind": "secrets", "name": "creds"},
                runner=fake_runner,
            )
            drift_by_name = {item["name"]: item for item in secret_drift["items"]}
            self.assertEqual(drift_by_name["object-json"]["status"], "error")
            self.assertIn("policy refused", drift_by_name["object-json"]["error"])

    def test_unknown_snapshot_raises(self) -> None:
        with self.assertRaises(SnapshotError):
            capture_snapshot("nope", {})


class EnvelopeAndServerTests(unittest.TestCase):
    """A2A trigger envelope shape, HTTP auth, rate limit, and CLI subcommands."""

    def test_trigger_envelope_matches_a2a_contract(self) -> None:
        sig = normalize_payload(
            load_adapter("generic"),
            {
                "id": "ep-42",
                "severity": "critical",
                "title": "Node down",
                "summary": "Node n1 not ready",
                "cluster": "prod-a",
                "namespace": "kube-system",
            },
            source="schedule",
        )[0]
        env = build_trigger_envelope(sig, decision=DECISION_DISPATCH)
        self.assertEqual(env["subject"], "a2a.trigger.signal-schedule.submit")
        payload = env["payload"]
        self.assertEqual(payload["trigger"]["origin"], "builtin")
        src, kind = payload["trigger"]["name"].split("/", 1)
        self.assertRegex(src, DNS_LABEL_RE)
        self.assertRegex(kind, DNS_LABEL_RE)
        self.assertTrue(payload["idempotencyKey"].startswith(payload["trigger"]["name"] + "/"))
        token = payload["idempotencyKey"].split("/", 2)[2]
        self.assertRegex(token, IDEMPOTENCY_TOKEN_RE)
        self.assertEqual(payload["schedule"], {})
        self.assertRegex(payload["delivery"]["jobKey"], DNS_LABEL_RE)
        for pk, pv in payload["parameters"].items():
            self.assertRegex(pk, TASK_PARAM_NAME_RE)
            self.assertRegex(pv, TASK_PARAM_VALUE_RE)

    def test_verify_request_auth_modes(self) -> None:
        body = b'{"hello":"world"}'
        test_key = "unit-test-signing-material-01"
        sig_hex = hmac.new(test_key.encode("utf-8"), body, hashlib.sha256).hexdigest()
        with mock.patch.dict(os.environ, {"TEST_HMAC_KEY": test_key, "TEST_BEARER": "tok-123"}, clear=False):
            ok, status, _ = verify_request_auth(
                {"mode": "hmac-sha256", "header": "X-Sig", "prefix": "sha256=", "hmac_signing_key_env": "TEST_HMAC_KEY"},
                {"X-Sig": f"sha256={sig_hex}"},
                body,
            )
            self.assertTrue(ok)
            self.assertEqual(status, 200)

            ok_bad, status_bad, _ = verify_request_auth(
                {"mode": "hmac-sha256", "header": "X-Sig", "prefix": "sha256=", "hmac_signing_key_env": "TEST_HMAC_KEY"},
                {"X-Sig": "sha256=deadbeef"},
                body,
            )
            self.assertFalse(ok_bad)
            self.assertEqual(status_bad, 401)

            ok_missing_env, status_missing, _ = verify_request_auth(
                {"mode": "hmac-sha256", "hmac_signing_key_env": "UNSET_ENV_VAR_XYZ"},
                {"X-Signature-256": f"sha256={sig_hex}"},
                body,
            )
            self.assertFalse(ok_missing_env)
            self.assertEqual(status_missing, 403)

            ok_b, status_b, _ = verify_request_auth(
                {"mode": "bearer", "token_env": "TEST_BEARER"},
                {"Authorization": "Bearer tok-123"},
                body,
            )
            self.assertTrue(ok_b)
            self.assertEqual(status_b, 200)

            # Multi-signature header (PagerDuty style)
            ok_multi, _, _ = verify_request_auth(
                {"mode": "hmac-sha256", "header": "X-PD", "prefix": "v1=", "hmac_signing_key_env": "TEST_HMAC_KEY"},
                {"X-PD": f"v1=0000, v1={sig_hex}"},
                body,
            )
            self.assertTrue(ok_multi)

            # Timestamp replay window
            ts = str(int(time.time()))
            ts_sig = hmac.new(test_key.encode("utf-8"), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
            ok_ts, _, _ = verify_request_auth(
                {
                    "mode": "hmac-sha256",
                    "header": "X-Sig",
                    "prefix": "sha256=",
                    "timestamp_header": "X-Ts",
                    "max_skew_seconds": 60,
                    "hmac_signing_key_env": "TEST_HMAC_KEY",
                },
                {"X-Sig": f"sha256={ts_sig}", "X-Ts": ts},
                body,
            )
            self.assertTrue(ok_ts)

    def test_http_server_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.yaml"
            hmac_val = "loopback-hmac-value"
            cfg_path.write_text(
                yaml.safe_dump(
                    {
                        "max_workers": 4,
                        "max_queued": 8,
                        "max_body_bytes": 1024,
                        "default_budget_per_hour": 2,
                        "sources": {
                            "grafana": {
                                "adapter": "grafana",
                                "auth": {
                                    "mode": "hmac-sha256",
                                    "header": "X-Grafana-Signature",
                                    "prefix": "sha256=",
                                    "hmac_signing_key_env": "P1_TEST_GRAFANA_KEY",
                                },
                            },
                            "open-hook": {
                                "adapter": "generic",
                                "auth": {"mode": "none"},
                                "budget_per_hour": 1,
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"P1_TEST_GRAFANA_KEY": hmac_val}, clear=False):
                cfg = load_server_config(cfg_path)
                srv = create_server(cfg, state_dir=root / "state", host="127.0.0.1", port=0)
                port = srv.server_address[1]
                base = f"http://127.0.0.1:{port}"
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                try:
                    code, _, health = _http_request(f"{base}/healthz")
                    self.assertEqual(code, 200)
                    self.assertEqual(health["status"], "ok")

                    body = json.dumps({"title": "Disk full", "severity": "critical", "alerts": []}).encode("utf-8")
                    # Bad HMAC -> 401
                    code, _, _ = _http_request(
                        f"{base}/v1/signals/grafana",
                        method="POST",
                        body=body,
                        headers={"X-Grafana-Signature": "sha256=bad"},
                    )
                    self.assertEqual(code, 401)

                    # Good HMAC -> 200 dispatch
                    digest = hmac.new(hmac_val.encode("utf-8"), body, hashlib.sha256).hexdigest()
                    code, _, resp = _http_request(
                        f"{base}/v1/signals/grafana",
                        method="POST",
                        body=body,
                        headers={"X-Grafana-Signature": f"sha256={digest}"},
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(resp["decision"], DECISION_DISPATCH)
                    self.assertIsNotNone(resp["trigger_envelope"])

                    # Bad JSON -> 400
                    code, _, _ = _http_request(
                        f"{base}/v1/signals/open-hook", method="POST", body=b"{not-json"
                    )
                    self.assertEqual(code, 400)

                    # Oversize -> 413
                    code, _, _ = _http_request(
                        f"{base}/v1/signals/open-hook", method="POST", body=b"x" * 2048
                    )
                    self.assertEqual(code, 413)

                    # Unknown source -> 404
                    code, _, _ = _http_request(
                        f"{base}/v1/signals/unknown", method="POST", body=b"{}"
                    )
                    self.assertEqual(code, 404)

                    # Rate limit 429 on second distinct signal
                    code1, _, _ = _http_request(
                        f"{base}/v1/signals/open-hook",
                        method="POST",
                        body=b'{"id":"r1","title":"first"}',
                    )
                    self.assertEqual(code1, 200)
                    code2, hdrs2, resp2 = _http_request(
                        f"{base}/v1/signals/open-hook",
                        method="POST",
                        body=b'{"id":"r2","title":"second"}',
                    )
                    self.assertEqual(code2, 429)
                    self.assertEqual(resp2["decision"], DECISION_RATE_LIMITED)
                    self.assertIn("Retry-After", hdrs2)

                    # Stats endpoint
                    code_s, _, stats = _http_request(f"{base}/v1/signals/stats")
                    self.assertEqual(code_s, 200)
                    self.assertEqual(stats["decisions"]["dispatch"], 2)
                    self.assertEqual(stats["decisions"]["rate-limited"], 1)
                finally:
                    srv.shutdown()
                    srv.server_close()
                    thread.join(timeout=5)

    def test_cli_subcommands_and_exit_codes(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        rc = cli_main(["list-adapters"], stdout=out, stderr=err)
        self.assertEqual(rc, EXIT_OK)
        self.assertEqual(len(json.loads(out.getvalue())), 11)

        out = io.StringIO()
        rc = cli_main(["list-snapshots"], stdout=out, stderr=err)
        self.assertEqual(rc, EXIT_OK)
        self.assertEqual(len(json.loads(out.getvalue())), 4)

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            out = io.StringIO()
            rc = cli_main(
                [
                    "ingest",
                    "--adapter",
                    "generic",
                    "--source",
                    "cli-test",
                    "--input",
                    "-",
                    "--state-dir",
                    str(state_dir),
                ],
                stdin=io.StringIO('{"id":"c1","title":"hello","severity":"info"}'),
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc, EXIT_OK)
            parsed = json.loads(out.getvalue())
            self.assertEqual(parsed["decision"], DECISION_DISPATCH)
            self.assertEqual(validate_signal(parsed["signal"]), [])

            # Invalid JSON -> exit 2
            rc_bad = cli_main(
                ["ingest", "--adapter", "generic", "--source", "cli-test", "--input", "-"],
                stdin=io.StringIO("{bad"),
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            self.assertEqual(rc_bad, EXIT_INVALID_INPUT)

            # Negative budget -> exit 2
            rc_neg = cli_main(
                [
                    "ingest",
                    "--adapter",
                    "generic",
                    "--source",
                    "cli-test",
                    "--input",
                    "-",
                    "--budget-per-hour",
                    "-1",
                ],
                stdin=io.StringIO("{}"),
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            self.assertEqual(rc_neg, EXIT_INVALID_INPUT)

            # Invalid target JSON on snapshot -> exit 2
            rc_snap = cli_main(
                ["snapshot", "--spec", "node-failure", "--target-json", "[]"],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            self.assertEqual(rc_snap, EXIT_INVALID_INPUT)

            # Capture live with stubbed processor
            storm = StormController(None)
            proc = SignalProcessor(
                storm,
                snapshot_dir=Path(tmp) / "snaps",
                snapshot_runner=lambda _argv, _t: CommandResult(0, b'{"kind":"Node"}', b""),
            )
            res = proc.process_payload(
                adapter_name="generic",
                source="live",
                payload={"id": "s1", "title": "t", "target": {"node": "n1", "kind": "Node"}},
                capture_live=True,
            )[0]
            self.assertIsNotNone(res["snapshot"])
            self.assertTrue(Path(res["signal"]["snapshot_ref"]).is_file())
            storm.close()


class ScalePhase2Tests(unittest.TestCase):
    """Scale Phase 2 tests: persistent SQLite, batching, correlation, budgets, pruning, caching, recorder."""

    def _sig(
        self,
        dedupe_id: str,
        *,
        state: str = "firing",
        severity: str = "warning",
        source: str = "am",
        cluster: str = "prod-a",
        location: str = "us-central1-a",
        namespace: str = "kube-system",
        workload: str = "",
        reason: str = "",
        kind: str = "alert",
        owner_team: str = "",
        owner_source: str = "none",
    ) -> dict[str, object]:
        sig = normalize_payload(
            load_adapter("generic"),
            {
                "id": dedupe_id,
                "kind": kind,
                "state": state,
                "severity": severity,
                "reason": reason,
                "title": f"alert {dedupe_id}",
                "cluster": cluster,
                "location": location,
                "namespace": namespace,
                "workload": workload or dedupe_id,
            },
            source=source,
        )[0]
        sig["owner"] = {
            "team": owner_team,
            "channel": "",
            "contacts": [owner_team] if owner_team else [],
            "source": owner_source,
        }
        return sig

    def test_persistent_connection_pragmas_and_reopen_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storm = StormController(tmp)
            try:
                conn1 = storm._conn
                assert conn1 is not None
                self.assertEqual(str(conn1.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
                self.assertEqual(int(conn1.execute("PRAGMA synchronous").fetchone()[0]), 1)
                self.assertEqual(int(conn1.execute("PRAGMA temp_store").fetchone()[0]), 2)
                self.assertEqual(int(conn1.execute("PRAGMA journal_size_limit").fetchone()[0]), 67_108_864)

                with mock.patch.object(storm, "_open_connection", wraps=storm._open_connection) as open_spy:
                    storm.evaluate(self._sig("p1"), now=1_700_000_000.0)
                    storm.evaluate(self._sig("p2"), now=1_700_000_001.0)
                    self.assertEqual(open_spy.call_count, 0)
                self.assertIs(storm._conn, conn1)

                # Simulate transient OperationalError requiring reopen.
                calls = {"n": 0}
                def flaky(conn: sqlite3.Connection) -> int:
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise sqlite3.OperationalError("simulated disconnect")
                    return int(conn.execute("SELECT 1").fetchone()[0])

                with storm._lock:
                    val = storm._run_with_conn_locked(flaky)
                self.assertEqual(val, 1)
                self.assertEqual(calls["n"], 2)
                self.assertIsNot(storm._conn, conn1)
            finally:
                storm.close()

    def test_buffered_stats_and_zero_writes_for_filtered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storm = StormController(tmp, StormConfig(platform_only=True, budget_per_hour=500, per_cluster_budget_per_hour=500, fleet_budget_per_hour=0))
            try:
                assert storm.db_path is not None
                ro = sqlite3.connect(str(storm.db_path))
                try:
                    ver_before = int(ro.execute("PRAGMA data_version").fetchone()[0])
                    # Send 60 filtered signals; must perform zero SQLite writes even past 50.
                    filtered_sigs = [
                        self._sig(
                            f"app-{i}",
                            namespace="payments",
                            severity="warning",
                            owner_team="payments",
                            owner_source="label",
                        )
                        for i in range(60)
                    ]
                    decs = storm.evaluate_batch(filtered_sigs, now=1_700_000_000.0)
                    self.assertTrue(all(d.decision == DECISION_FILTERED for d in decs))
                    ver_after = int(ro.execute("PRAGMA data_version").fetchone()[0])
                    self.assertEqual(ver_before, ver_after)
                    self.assertEqual(ro.execute("SELECT COUNT(*) FROM stats").fetchone()[0], 0)

                    # stats() flushes buffered increments.
                    st = storm.stats()
                    self.assertEqual(st["total"], 60)
                    self.assertEqual(st["decisions"][DECISION_FILTERED], 60)
                finally:
                    ro.close()

                # Non-filtered batch of 50 auto-flushes stats into SQLite.
                ok_sigs = [self._sig(f"sys-{i}", namespace="kube-system") for i in range(50)]
                storm.evaluate_batch(ok_sigs, now=1_700_000_010.0)
                check = sqlite3.connect(str(storm.db_path))
                try:
                    row = check.execute("SELECT metric_value FROM stats WHERE metric_key = 'total'").fetchone()
                    self.assertEqual(int(row[0]), 110)
                finally:
                    check.close()
            finally:
                storm.close()

    def test_legacy_schema_migration_and_batch_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "storm_state.db"
            conn = sqlite3.connect(str(db))
            conn.executescript(
                """
                CREATE TABLE episodes (
                    episode_key TEXT PRIMARY KEY, signal_id TEXT NOT NULL, source TEXT NOT NULL,
                    kind TEXT NOT NULL, adapter TEXT NOT NULL, state TEXT NOT NULL,
                    severity TEXT NOT NULL, fold_key TEXT NOT NULL, parent_episode_key TEXT NOT NULL,
                    title TEXT NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
                    resolved_at REAL, count INTEGER NOT NULL, folded_count INTEGER NOT NULL
                );
                CREATE TABLE source_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, ts REAL NOT NULL
                );
                CREATE TABLE stats (metric_key TEXT PRIMARY KEY, metric_value INTEGER NOT NULL);
                """
            )
            conn.commit()
            conn.close()

            storm = StormController(tmp, StormConfig(platform_only=True))
            try:
                cols = {r[1] for r in storm._conn.execute("PRAGMA table_info(episodes)").fetchall()}  # type: ignore[union-attr]
                self.assertTrue({"incident_key", "affected_clusters_json", "affected_cluster_count", "session_id", "cluster"}.issubset(cols))
                se_cols = {r[1] for r in storm._conn.execute("PRAGMA table_info(source_events)").fetchall()}  # type: ignore[union-attr]
                self.assertIn("cluster", se_cols)

                batch = [
                    self._sig("f1", namespace="payments", severity="warning", owner_team="app", owner_source="label"),
                    self._sig("k1", namespace="kube-system"),
                    self._sig("k1", namespace="kube-system"),
                ]
                res = storm.evaluate_batch(batch, now=1_700_000_000.0)
                self.assertEqual([r.decision for r in res], [DECISION_FILTERED, DECISION_DISPATCH, DECISION_DEDUPED])
            finally:
                storm.close()

    def test_cross_cluster_incident_correlation(self) -> None:
        from agentic.signals.schema import compute_incident_key, location_to_region

        self.assertEqual(location_to_region("us-central1-a"), "us-central1")
        self.assertEqual(location_to_region("us-central1"), "us-central1")
        self.assertEqual(location_to_region(""), "fleet")
        self.assertEqual(
            compute_incident_key("am", "alert", {"location": "europe-west4-b"}, "NodeNotReady"),
            "am/alert/europe-west4/NodeNotReady",
        )

        storm = StormController(None, StormConfig(budget_per_hour=500, fleet_budget_per_hour=0))
        try:
            t0 = 1_700_000_000.0
            # First 2 distinct clusters behave identically (both dispatch).
            s1 = self._sig("n1", cluster="c1", location="us-central1-a", reason="NodeNotReady")
            s2 = self._sig("n2", cluster="c2", location="us-central1-b", reason="NodeNotReady")
            self.assertEqual(storm.evaluate(s1, now=t0).decision, DECISION_DISPATCH)
            self.assertEqual(storm.evaluate(s2, now=t0 + 1).decision, DECISION_DISPATCH)

            # 3rd..25th distinct clusters fold into parent s1; sample capped at 20.
            for i in range(3, 26):
                zone = ("a", "b", "c")[i % 3]
                si = self._sig(f"n{i}", cluster=f"c{i}", location=f"us-central1-{zone}", reason="NodeNotReady")
                dec = storm.evaluate(si, now=t0 + i)
                self.assertEqual(dec.decision, DECISION_FOLDED)
                self.assertEqual(dec.parent_episode_key, s1["episode_key"])
                self.assertEqual(dec.affected_cluster_count, i)
                self.assertLessEqual(len(dec.affected_clusters), 20)

            parent = storm.get_episode(str(s1["episode_key"]))
            assert parent is not None
            self.assertEqual(parent["affected_cluster_count"], 25)
            self.assertEqual(len(parent["affected_clusters"]), 20)

            # Critical alert must NOT fold into warning parent.
            crit = self._sig("crit-1", cluster="c99", location="us-central1-a", reason="NodeNotReady", severity="critical")
            self.assertEqual(storm.evaluate(crit, now=t0 + 30).decision, DECISION_DISPATCH)
        finally:
            storm.close()

    def test_folded_child_resolve_suppressed_and_resolved_budget(self) -> None:
        storm = StormController(
            None,
            StormConfig(
                fold_window_seconds=600,
                budget_per_hour=100,
                per_cluster_budget_per_hour=100,
                fleet_budget_per_hour=0,
                resolved_budget_per_hour=2,
                fleet_resolved_budget_per_hour=3,
            ),
        )
        try:
            t0 = 1_700_000_000.0
            p = self._sig("p", workload="same", source="s1")
            ch = self._sig("ch", workload="same", source="s1")
            self.assertEqual(storm.evaluate(p, now=t0).decision, DECISION_DISPATCH)
            self.assertEqual(storm.evaluate(ch, now=t0 + 1).decision, DECISION_FOLDED)

            # Resolving folded child is suppressed and decrements parent folded_count.
            r_ch = storm.evaluate(self._sig("ch", workload="same", source="s1", state="resolved"), now=t0 + 2)
            self.assertEqual(r_ch.decision, DECISION_DEDUPED)
            parent_row = storm.get_episode(str(p["episode_key"]))
            assert parent_row is not None
            self.assertEqual(parent_row["folded_count"], 0)

            # Resolving parent succeeds (1/2 for s1, 1/3 fleet).
            r_p = storm.evaluate(self._sig("p", workload="same", source="s1", state="resolved"), now=t0 + 3)
            self.assertEqual(r_p.decision, DECISION_RESOLVED_UPDATE)

            # 2nd parent resolve for s1 succeeds (2/2 for s1, 2/3 fleet).
            p2 = self._sig("p2", workload="w2", source="s1")
            self.assertEqual(storm.evaluate(p2, now=t0 + 4).decision, DECISION_DISPATCH)
            self.assertEqual(storm.evaluate(self._sig("p2", workload="w2", source="s1", state="resolved"), now=t0 + 5).decision, DECISION_RESOLVED_UPDATE)

            # 3rd parent resolve for s1 is rate-limited by per-source resolved budget (2).
            p3 = self._sig("p3", workload="w3", source="s1")
            self.assertEqual(storm.evaluate(p3, now=t0 + 6).decision, DECISION_DISPATCH)
            r_p3 = storm.evaluate(self._sig("p3", workload="w3", source="s1", state="resolved"), now=t0 + 7)
            self.assertEqual(r_p3.decision, DECISION_RATE_LIMITED)
            self.assertEqual(storm.get_episode(str(p3["episode_key"]))["state"], "resolved")  # type: ignore[index]

            # Another source s2 gets 3rd fleet slot, then 4th hits fleet_resolved_budget_per_hour=3.
            q1 = self._sig("q1", workload="q1", source="s2")
            q2 = self._sig("q2", workload="q2", source="s2")
            storm.evaluate_batch([q1, q2], now=t0 + 8)
            self.assertEqual(storm.evaluate(self._sig("q1", workload="q1", source="s2", state="resolved"), now=t0 + 9).decision, DECISION_RESOLVED_UPDATE)
            self.assertEqual(storm.evaluate(self._sig("q2", workload="q2", source="s2", state="resolved"), now=t0 + 10).decision, DECISION_RATE_LIMITED)
        finally:
            storm.close()

    def test_fairness_budgets_per_cluster_and_fleet(self) -> None:
        storm = StormController(
            None,
            StormConfig(budget_per_hour=10, per_cluster_budget_per_hour=2, fleet_budget_per_hour=3),
        )
        try:
            t0 = 1_700_000_000.0
            self.assertEqual(storm.evaluate(self._sig("a1", cluster="c1"), now=t0).decision, DECISION_DISPATCH)
            self.assertEqual(storm.evaluate(self._sig("a2", cluster="c1"), now=t0 + 1).decision, DECISION_DISPATCH)
            # 3rd on c1 blocked by per_cluster_budget_per_hour=2.
            d_c1 = storm.evaluate(self._sig("a3", cluster="c1"), now=t0 + 2)
            self.assertEqual(d_c1.decision, DECISION_RATE_LIMITED)
            self.assertIn("cluster", d_c1.reason)
            # c2 on same source still allowed (3/3 fleet).
            self.assertEqual(storm.evaluate(self._sig("b1", cluster="c2"), now=t0 + 3).decision, DECISION_DISPATCH)
            # Another source blocked by fleet_budget_per_hour=3.
            d_fleet = storm.evaluate(self._sig("c1-x", source="other", cluster="c3"), now=t0 + 4)
            self.assertEqual(d_fleet.decision, DECISION_RATE_LIMITED)
            self.assertIn("fleet", d_fleet.reason)
        finally:
            storm.close()

    def test_retention_chunked_pruning_index_and_session_helpers(self) -> None:
        storm = StormController(
            None,
            StormConfig(
                retention_seconds=100,
                stale_firing_retention_seconds=200,
                info_retention_seconds=100,
                max_episodes=3,
                prune_interval_seconds=60,
                prune_batch_limit=10,
                budget_per_hour=0,
                per_cluster_budget_per_hour=0,
                fleet_budget_per_hour=0,
            ),
        )
        try:
            t0 = 1_700_000_000.0
            s_res = self._sig("res-1")
            s_fire = self._sig("fire-1")
            s_info = self._sig("info-1", state="info")
            storm.evaluate_batch([s_res, s_fire, s_info], now=t0)
            storm.evaluate(self._sig("res-1", state="resolved"), now=t0 + 1)

            self.assertTrue(storm.set_episode_session(str(s_fire["episode_key"]), "sess-abc"))
            self.assertEqual(storm.get_episode_session(str(s_fire["episode_key"])), "sess-abc")
            self.assertEqual(storm.get_episode_session("missing"), "")

            # Advance past all TTLs; trigger via a resolved-missing (non-dispatch) decision.
            storm.evaluate(self._sig("nope", state="resolved"), now=t0 + 500)
            assert storm._conn is not None
            remaining = int(storm._conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0])
            self.assertEqual(remaining, 0)

            # Verify max_episodes hard cap trims oldest rows.
            storm.evaluate_batch([self._sig(f"m{i}") for i in range(5)], now=t0 + 600)
            remaining2 = int(storm._conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0])
            self.assertEqual(remaining2, 3)

            # Verify idx_episodes_kind_state_last_seen is used.
            plan = storm._conn.execute(
                "EXPLAIN QUERY PLAN SELECT DISTINCT source FROM episodes "
                "WHERE kind = 'pr-event' AND state = 'firing' AND last_seen >= 0"
            ).fetchall()
            self.assertIn("idx_episodes_kind_state_last_seen", " ".join(str(r["detail"]) for r in plan))
        finally:
            storm.close()

    def test_processor_caches_and_skips_resolve_owner_for_filtered_and_dup(self) -> None:
        from agentic.signals import adapters as sig_adapters
        from agentic.signals import recorder as sig_recorder
        from agentic.signals import routing as sig_routing

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / ".github").mkdir(parents=True)
            co = repo / ".github" / "CODEOWNERS"
            co.write_text("namespaces/pay/ @acme/pay\n", encoding="utf-8")

            with mock.patch.object(sig_routing, "parse_codeowners", wraps=sig_routing.parse_codeowners) as parse_spy:
                sig_for_route = self._sig("r1", namespace="pay")
                resolve_owner(sig_for_route, repo_dir=repo)
                resolve_owner(sig_for_route, repo_dir=repo)
                self.assertEqual(parse_spy.call_count, 1)
                co.write_text("namespaces/pay/ @acme/payments-v2\n", encoding="utf-8")
                updated_owner = resolve_owner(sig_for_route, repo_dir=repo)
                self.assertEqual(updated_owner["team"], "acme/payments-v2")
                self.assertEqual(parse_spy.call_count, 2)

            storm = StormController(None, StormConfig(platform_only=True))
            try:
                proc = SignalProcessor(storm, repo_dir=repo)
                with (
                    mock.patch.object(sig_adapters, "_read_yaml_mapping", wraps=sig_adapters._read_yaml_mapping) as ad_spy,
                    mock.patch.object(sig_recorder, "_read_spec_file", wraps=sig_recorder._read_spec_file) as sp_spy,
                ):
                    proc.get_adapter("generic")
                    proc.get_adapter("generic")
                    self.assertEqual(ad_spy.call_count, 1)
                    proc.get_snapshot_spec("node-failure")
                    proc.get_snapshot_spec("node-failure")
                    self.assertEqual(sp_spy.call_count, 1)

                from agentic.signals import server as sig_server

                with mock.patch.object(sig_server, "resolve_owner", wraps=resolve_owner) as owner_spy:
                    # Filtered pr-event (state=info via labeled) skips resolve_owner.
                    proc.process_payload(
                        adapter_name="github-pr",
                        source="gh",
                        payload={
                            "action": "labeled",
                            "number": 1,
                            "repository": {"full_name": "acme/repo"},
                            "pull_request": {"number": 1, "title": "t", "head": {"ref": "feat/x", "sha": "abc"}},
                        },
                        now=1_700_000_000.0,
                    )
                    self.assertEqual(owner_spy.call_count, 0)

                    # First dispatch resolves owner; duplicate skips resolve_owner.
                    proc.process_payload(
                        adapter_name="generic",
                        source="am",
                        payload={"id": "d1", "title": "t", "namespace": "kube-system"},
                        now=1_700_000_001.0,
                    )
                    self.assertEqual(owner_spy.call_count, 1)
                    proc.process_payload(
                        adapter_name="generic",
                        source="am",
                        payload={"id": "d1", "title": "t", "namespace": "kube-system"},
                        now=1_700_000_002.0,
                    )
                    self.assertEqual(owner_spy.call_count, 1)
            finally:
                storm.close()

    def test_adapter_dropped_count_and_max_items_override(self) -> None:
        from agentic.signals.server import format_ingest_response

        storm = StormController(None, StormConfig(budget_per_hour=0, per_cluster_budget_per_hour=0, fleet_budget_per_hour=0))
        try:
            proc = SignalProcessor(storm)
            alerts = [{"status": "firing", "fingerprint": f"fp-{i}", "labels": {"alertname": f"A{i}"}} for i in range(120)]
            results, dropped = proc.process_payload_with_meta(
                adapter_name="alertmanager", source="am", payload={"alerts": alerts}
            )
            self.assertEqual(len(results), 100)
            self.assertEqual(dropped, 20)
            resp = format_ingest_response(results, dropped_count=dropped)
            self.assertEqual(resp["dropped_count"], 20)

            # Override max_items up to 1000.
            results2, dropped2 = proc.process_payload_with_meta(
                adapter_name="alertmanager", source="am", payload={"alerts": alerts}, max_items=200
            )
            self.assertEqual(len(results2), 120)
            self.assertEqual(dropped2, 0)

            # Ceiling clamped at 1000.
            many = [{"id": f"x-{i}", "title": "t"} for i in range(1050)]
            from agentic.signals.adapters import normalize_payload_with_meta

            sigs, meta = normalize_payload_with_meta(load_adapter("generic"), many, source="am", max_items=5000)
            self.assertEqual(len(sigs), 1000)
            self.assertEqual(meta["dropped_count"], 50)
        finally:
            storm.close()

    def test_recorder_semaphore_streaming_compact_prune_and_chunk_size(self) -> None:
        import sys
        from agentic.signals.recorder import (
            _streaming_runner,
            load_snapshot_spec,
            prune_snapshot_dir,
        )

        # node-failure.yaml nodes-summary includes --chunk-size=200.
        nf = load_snapshot_spec("node-failure")
        ns_cmd = next(c for c in nf["commands"] if c["name"] == "nodes-summary")
        self.assertIn("--chunk-size=200", ns_cmd["argv"])
        self.assertIsNone(validate_command(ns_cmd["argv"]))

        # Saturated semaphore skips non-blockingly with status="skipped".
        sem = threading.BoundedSemaphore(1)
        sem.acquire()
        try:
            skipped = capture_snapshot("node-failure", {"node": "n1"}, semaphore=sem)
            self.assertEqual(validate_snapshot(skipped), [])
            self.assertEqual(skipped["status"], "skipped")
        finally:
            sem.release()

        # Streaming runner stops reading at max_output_bytes + 1 and terminates.
        res = _streaming_runner(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'X' * (1024 * 1024 * 10)); sys.stdout.flush()"],
            timeout_seconds=5.0,
            max_output_bytes=128,
        )
        self.assertTrue(res.truncated_early)
        self.assertEqual(len(res.stdout), 129)

        # Total timeout bounds concurrent snapshot commands.
        def slow_runner(_argv: list[str], timeout: float) -> CommandResult:
            time.sleep(min(timeout, 2.0))
            return CommandResult(0, b"ok", b"")

        started = time.monotonic()
        timed = capture_snapshot(
            "node-failure",
            {"node": "n1"},
            total_timeout_seconds=0.15,
            runner=slow_runner,
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5)
        self.assertTrue(any(it["status"] == "timeout" for it in timed["items"]))

        # Compact JSON output and prune_snapshot_dir (TTL, max_files, max_bytes).
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            out = sdir / "compact.json"
            capture_snapshot(
                "node-failure",
                {"node": "n1"},
                output_path=out,
                runner=lambda _a, _t: CommandResult(0, b"{}", b""),
            )
            raw_text = out.read_text(encoding="utf-8")
            self.assertEqual(len(raw_text.splitlines()), 1)
            out.unlink()

            now_ts = 1_700_000_000.0
            for idx, (age, size) in enumerate([(1000, 10), (50, 100), (40, 100), (30, 100), (20, 100)]):
                p = sdir / f"s{idx}.json"
                p.write_bytes(b"a" * size)
                os.utime(p, (now_ts - age, now_ts - age))
            removed = prune_snapshot_dir(sdir, max_files=3, max_bytes=250, ttl_seconds=500, now=now_ts)
            # s0 expired by TTL (4 left, 400B); s1 removed by max_files (3 left, 300B); s2 removed by max_bytes (2 left, 200B).
            self.assertEqual(removed, 3)
            self.assertEqual(sorted(p.name for p in sdir.glob("*.json")), ["s3.json", "s4.json"])


if __name__ == "__main__":
    unittest.main()
