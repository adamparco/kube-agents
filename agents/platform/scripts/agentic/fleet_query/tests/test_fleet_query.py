"""Offline unit tests for `agentic.fleet_query` (all external commands and HTTP stubbed)."""

from __future__ import annotations

import ast
import datetime
import gzip
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[3]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import api_policy  # noqa: E402
from agentic.fleet_query import (  # noqa: E402
    ANALYSIS_SCHEMA,
    EXIT_ERROR,
    EXIT_INVALID_ARGS,
    EXIT_OK,
    EXIT_POLICY_REFUSED,
    FLEET_QUERY_SCHEMA,
    FileTTLCache,
    InvalidQueryError,
    PolicyRefusedError,
    analyzer,
    calculate_extended_channel_surcharge,
    cli,
    discovery,
    estimate_price,
    gcp,
    k8s,
    knowledge,
    pad_autopilot_ratio,
    parse_k8s_qty,
    percentile,
    pricing,
    query_gcp,
    query_k8s,
    query_knowledge,
    run_analysis,
)


def _ok_json(obj: object, duration_ms: int = 5) -> tuple[int, bytes, bytes, int]:
    return 0, json.dumps(obj).encode("utf-8"), b"", duration_ms


def _run_cli(argv: list[str], *, stdin_text: str | None = None) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    if stdin_text is not None:
        fake_stdin = SimpleNamespace(buffer=io.BytesIO(stdin_text.encode("utf-8")))
        with mock.patch("sys.stdin", fake_stdin), redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
    else:
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class CacheTest(unittest.TestCase):
    def test_atomic_set_get_and_ttl_expiry(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            cache = FileTTLCache(tmp, default_ttl_seconds=60.0, clock=lambda: now[0])
            key = cache.make_key("k8s", {"b": 2, "a": 1})
            self.assertEqual(key, cache.make_key("k8s", {"a": 1, "b": 2}))
            self.assertEqual((False, None), cache.get(key))

            cache.set(key, {"rows": [1, 2, 3]})
            self.assertEqual((True, {"rows": [1, 2, 3]}), cache.get(key))
            # Sharded under 2-hex-char prefix with no stray temp files left behind.
            self.assertEqual([key[:2]], os.listdir(tmp))
            self.assertEqual([f"{key}.json"], os.listdir(Path(tmp) / key[:2]))

            now[0] = 1061.0
            self.assertEqual((False, None), cache.get(key))

    def test_rejects_non_hex_keys_and_corrupt_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = FileTTLCache(tmp, default_ttl_seconds=60.0)
            self.assertEqual((False, None), cache.get("../escape"))
            cache.set("../escape", {"bad": True})
            self.assertEqual([], os.listdir(tmp))

            bad_key = "a" * 64
            (Path(tmp) / f"{bad_key}.json").write_text("{not-json", encoding="utf-8")
            self.assertEqual((False, None), cache.get(bad_key))

    def test_disabled_when_ttl_zero_or_dir_none(self):
        self.assertFalse(FileTTLCache(None).enabled)
        with tempfile.TemporaryDirectory() as tmp:
            cache = FileTTLCache(tmp, default_ttl_seconds=0.0)
            self.assertFalse(cache.enabled)
            key = "b" * 64
            cache.set(key, {"x": 1})
            self.assertEqual([], os.listdir(tmp))


class DiscoveryTest(unittest.TestCase):
    def test_parse_cluster_spec_and_context(self):
        target = discovery.parse_cluster_spec("demo-proj/us-central1/prod-a")
        self.assertEqual("gke_demo-proj_us-central1_prod-a", target.context)
        self.assertEqual("demo-proj/us-central1/prod-a", target.canonical_ref)

        parsed = discovery.parse_context_name("gke_demo-proj_us-east4_stage-b")
        self.assertEqual(("demo-proj", "us-east4", "stage-b"), (parsed.project, parsed.location, parsed.cluster))

        with self.assertRaises(InvalidQueryError):
            discovery.parse_cluster_spec("bad/spec")
        with self.assertRaises(InvalidQueryError):
            discovery.parse_cluster_spec("UPPER/us-central1/prod")

    def test_resolve_targets_deduplicates_and_excludes(self):
        included, excluded, receipts = discovery.resolve_targets(
            clusters=["demo-proj/us-central1/a", "demo-proj/us-central1/b"],
            contexts=["gke_demo-proj_us-central1_a", "custom-ctx"],
            exclude=["demo-proj/us-central1/b"],
        )
        self.assertEqual([], receipts)
        self.assertEqual(["gke_demo-proj_us-central1_a", "custom-ctx"], [t.context for t in included])
        self.assertEqual(["gke_demo-proj_us-central1_b"], excluded)

    def test_discover_kubeconfig_and_gcloud(self):
        def runner(argv, timeout):
            if argv[:2] == ["kubectl", "config"]:
                return 0, b"ctx-1\nctx-2\n", b"", 4
            if argv[:4] == ["gcloud", "container", "clusters", "list"]:
                return _ok_json([{"name": "c1", "location": "us-central1"}, {"name": "c2", "zone": "us-east1-b"}])
            raise AssertionError(argv)

        targets, excluded, receipts = discovery.resolve_targets(exclude=["ctx-2"], runner=runner)
        self.assertEqual(["ctx-1"], [t.context for t in targets])
        self.assertEqual(["ctx-2"], excluded)
        self.assertEqual(1, len(receipts))
        self.assertTrue(receipts[0].to_dict().get("timestamp"))

        gc_inc, gc_exc, gc_rec = discovery.discover_gcloud_clusters(
            project="demo-proj", exclude=["c2"], runner=runner
        )
        self.assertEqual(["gke_demo-proj_us-central1_c1"], [t.context for t in gc_inc])
        self.assertEqual(["demo-proj/us-east1-b/c2"], gc_exc)
        self.assertEqual(0, gc_rec.exit_code)


class K8sQueryTest(unittest.TestCase):
    def test_receipt_covers_full_stdout_at_execution_and_survives_cache(self):
        raw = b'{"items":[{"metadata":{"name":"one"}},{"metadata":{"name":"two"}}]}\n'
        stamp = "2026-12-24T12:00:00Z"
        with tempfile.TemporaryDirectory() as tmp:
            args = dict(resource="pods", contexts=["ctx"], limit=1, cache_dir=tmp,
                        runner=lambda *_: (0, raw, b"diagnostic", 3))
            with mock.patch("agentic.fleet_query.utc_now_iso", return_value=stamp):
                live = query_k8s(**args)
            cached = query_k8s(**args)
        self.assertTrue(cached["aggregates"]["cache_hit"])
        self.assertEqual(live["receipts"], cached["receipts"])
        receipt, = live["receipts"]
        self.assertEqual(receipt.get("timestamp"), stamp)
        self.assertEqual(receipt["stdout_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertNotIn("diagnostic", json.dumps(receipt))
        self.assertEqual(cached["receipt_bundle"]["receipts"], [])
        self.assertEqual(cached["receipt_bundle"]["omitted"], 1)

    def test_summary_includes_only_bounded_ledger_metadata(self):
        raw = b'{"items":[{"metadata":{"name":"private-output"}}]}'
        result = query_k8s(resource="pods", contexts=[f"private-context-{i}" for i in range(12)],
                           summary=True, runner=lambda *_: (0, raw, b"private-error", 2))
        self.assertNotIn("receipts", result)
        self.assertIn("receipt_bundle", result)
        bundle = result["receipt_bundle"]
        self.assertNotIn("private-", json.dumps(bundle))
        self.assertEqual(len(bundle["receipts"]), 8)
        self.assertEqual(bundle["omitted"], 4)
        for row in bundle["receipts"]:
            self.assertEqual(set(row), {"command", "exit_code", "timestamp", "stdout_sha256"})
            self.assertEqual(row["stdout_sha256"], hashlib.sha256(raw).hexdigest())
            self.assertNotEqual(row["stdout_sha256"], bundle["bundle_sha256"])

    def test_malformed_or_policy_refused_page_never_has_a_digest(self):
        for body in (b'{"items":[', b'{"kind":"SecretList"}', b'{"items":[{"kind":"Secret"}]}'):
            with self.subTest(body=body):
                result = query_k8s(resource="pods", contexts=["ctx"], runner=lambda *_: (0, body, b"", 1))
                self.assertEqual(result["clusters_failed"], 1)
                receipt, = result["receipt_bundle"]["receipts"]
                self.assertEqual(receipt["stdout_sha256"], "")
                self.assertEqual(receipt["timestamp"], result["receipts"][0]["timestamp"])

    def test_incomplete_stdout_never_gets_an_output_digest(self):
        for code, partial in ((124, b"timeout prefix"), (74, b"broker prefix"), (1, b"")):
            with self.subTest(code=code):
                result = query_k8s(resource="pods", contexts=["ctx"], max_retries=0,
                                   runner=lambda *_: (code, partial, b"failed", 1))
                receipt, = result["receipts"]
                self.assertEqual(receipt["exit_code"], code)
                self.assertEqual(receipt["stdout_sha256"], "")
                self.assertRegex(receipt["timestamp"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_pagination_projection_filtering_and_grouping(self):
        calls: list[list[str]] = []

        def runner(argv, timeout):
            calls.append(list(argv))
            raw = argv[-1]
            ctx = argv[1].split("=", 1)[1]
            if ctx == "ctx-a" and "continue=tok2" not in raw:
                return _ok_json(
                    {
                        "kind": "PodList",
                        "metadata": {"continue": "tok2"},
                        "items": [
                            {
                                "metadata": {
                                    "name": "web-1",
                                    "namespace": "default",
                                    "labels": {"app.kubernetes.io/name": "web"},
                                },
                                "spec": {"containers": [{"image": "nginx:1.25"}]},
                                "status": {"phase": "Running", "containerStatuses": [{"restartCount": 0}]},
                            },
                            {
                                "metadata": {"name": "job-1", "namespace": "default", "labels": {}},
                                "spec": {"containers": [{"image": "busybox:1.36"}]},
                                "status": {"phase": "Succeeded", "containerStatuses": [{"restartCount": 0}]},
                            },
                        ],
                    }
                )
            if ctx == "ctx-a" and "continue=tok2" in raw:
                return _ok_json(
                    {
                        "kind": "PodList",
                        "metadata": {},
                        "items": [
                            {
                                "metadata": {
                                    "name": "api-1",
                                    "namespace": "default",
                                    "labels": {"app.kubernetes.io/name": "api"},
                                },
                                "spec": {"containers": [{"image": "nginx:1.26"}, {"image": "envoy:1.29"}]},
                                "status": {"phase": "Running", "containerStatuses": [{"restartCount": 3}]},
                            }
                        ],
                    }
                )
            raise AssertionError(argv)

        res = query_k8s(
            resource="pods",
            contexts=["ctx-a", "ctx-skip"],
            exclude=["ctx-skip"],
            namespace="default",
            fields=[
                'name=metadata.name,phase=status.phase,app=metadata.labels["app.kubernetes.io/name"],'
                "first_img=spec.containers[0].image,all_imgs=spec.containers[*].image"
            ],
            where=["status.phase==Running", "spec.containers[*].image contains nginx", 'metadata.labels["app.kubernetes.io/name"] exists'],
            group_by="app",
            page_size=2,
            runner=runner,
        )
        self.assertEqual(FLEET_QUERY_SCHEMA, res["schema"])
        self.assertEqual(1, res["clusters_total"])
        self.assertEqual(1, res["clusters_succeeded"])
        self.assertEqual(0, res["clusters_failed"])
        self.assertEqual(["ctx-skip"], res["clusters_excluded"])
        self.assertEqual(3, res["items_scanned"])
        self.assertEqual(2, res["items_matched"])
        self.assertEqual({"total": 2, "by_cluster": {"ctx-a": 2}, "by_group": {"api": 1, "web": 1}}, res["aggregates"])
        self.assertEqual(2, len(calls))
        self.assertTrue(all("--raw" in c for c in calls))
        self.assertIn("/api/v1/namespaces/default/pods?limit=2", calls[0][-1])
        self.assertIn("continue=tok2", calls[1][-1])
        self.assertEqual(2, len(res["receipts"]))
        self.assertEqual(64, len(res["receipts"][0]["stdout_sha256"]))

    def test_predicate_operators(self):
        item = {
            "metadata": {"name": "p1", "labels": {"env": "prod", "tier": "backend"}},
            "status": {"phase": "Running", "restarts": 4},
        }
        cases = [
            ("status.phase==Running", True),
            ("status.phase!=Pending", True),
            ("status.phase==Pending", False),
            ("status.restarts>2", True),
            ("status.restarts>=4", True),
            ("status.restarts<4", False),
            ("status.restarts<=4", True),
            ("metadata.labels.env in prod,staging", True),
            ("metadata.labels.env not_in dev,qa", True),
            ("metadata.labels.env not_in prod,qa", False),
            ("metadata.name contains p1", True),
            ("metadata.labels.tier exists", True),
            ("metadata.deletionTimestamp !exists", True),
            ("!exists metadata.deletionTimestamp", True),
            ("metadata.labels.missing exists", False),
        ]
        for expr, expected in cases:
            with self.subTest(expr=expr):
                pred = k8s.parse_predicates([expr])[0]
                self.assertEqual(expected, k8s.evaluate_predicate(pred, item, {}))

    def test_secrets_refused_in_every_spelling(self):
        called = False

        def runner(argv, timeout):
            nonlocal called
            called = True
            return 0, b"{}", b"", 1

        for resource in (
            "secrets",
            "secret",
            "SECRETS",
            "secrets.v1.",
            "/api/v1/secrets",
            "/api/v1/namespaces/default/secrets",
            "/api/v1/namespaces/default/secrets/my-item",
            "/api/v1/%73ecrets",
            "/api/v1/pods/../secrets",
        ):
            with self.subTest(resource=resource):
                with self.assertRaises(PolicyRefusedError):
                    query_k8s(resource=resource, contexts=["ctx-a"], runner=runner)
        self.assertFalse(called)

        code, out, _ = _run_cli(["k8s", "--resource", "secrets", "--contexts", "ctx-a"])
        self.assertEqual(EXIT_POLICY_REFUSED, code)
        self.assertEqual([], json.loads(out)["rows"])

    def test_api_resources_discovery_fallback_and_partial_failure(self):
        def runner(argv, timeout):
            ctx = argv[1].split("=", 1)[1]
            if ctx == "ctx-bad":
                return 1, b"", b"connection refused", 10
            if "api-resources" in argv:
                return 0, b"widgets   wdg   example.io/v1alpha1   true   Widget\n", b"", 3
            self.assertIn("/apis/example.io/v1alpha1/namespaces/ns1/widgets?limit=50", argv[-1])
            return _ok_json({"kind": "WidgetList", "items": [{"metadata": {"name": "w1", "namespace": "ns1"}}]})

        res = query_k8s(resource="widgets", namespace="ns1", contexts=["ctx-good", "ctx-bad"], page_size=50, runner=runner)
        self.assertEqual(2, res["clusters_total"])
        self.assertEqual(1, res["clusters_succeeded"])
        self.assertEqual(1, res["clusters_failed"])
        self.assertEqual(1, len(res["rows"]))
        self.assertEqual("ctx-bad", res["errors"][0]["cluster"])

    def test_cache_hit_skips_kubectl(self):
        counter = [0]

        def runner(argv, timeout):
            counter[0] += 1
            return _ok_json({"kind": "NamespaceList", "items": [{"metadata": {"name": "default"}}]})

        with tempfile.TemporaryDirectory() as tmp:
            first = query_k8s(resource="namespaces", contexts=["ctx-a"], cache_dir=tmp, cache_ttl=120, runner=runner)
            second = query_k8s(resource="namespaces", contexts=["ctx-a"], cache_dir=tmp, cache_ttl=120, runner=runner)
        self.assertEqual(1, counter[0])
        self.assertNotIn("cache_hit", first["aggregates"])
        self.assertTrue(second["aggregates"]["cache_hit"])
        self.assertEqual(first["rows"], second["rows"])

    def test_clusters_mapping_limit_truncation_and_api_resources_secret_refusal(self):
        def runner(argv, timeout):
            if "api-resources" in argv:
                return 0, b"secrets   sec   v1   true   Secret\n", b"", 2
            self.assertEqual("--context=gke_demo-proj_us-central1_c1", argv[1])
            return _ok_json(
                {
                    "kind": "NodeList",
                    "metadata": {"continue": "more"},
                    "items": [{"metadata": {"name": f"n{i}"}} for i in range(5)],
                }
            )

        res = query_k8s(
            resource="nodes",
            clusters=["demo-proj/us-central1/c1"],
            fields=["metadata.name"],
            limit=3,
            page_size=5,
            runner=runner,
        )
        self.assertTrue(res["truncated"])
        self.assertEqual(3, len(res["rows"]))

        alias_res = query_k8s(resource="sec", contexts=["ctx-a"], runner=runner)
        self.assertEqual(1, alias_res["clusters_failed"])
        self.assertEqual([], alias_res["rows"])


class GcpQueryTest(unittest.TestCase):
    def test_auto_mode_refuses_without_broker_env(self):
        with self.assertRaises(PolicyRefusedError) as ctx:
            query_gcp(path="cloudbilling.googleapis.com/v1/services", auth_mode="auto", environ={})
        self.assertEqual(gcp.RULE_AUTH_REQUIRED, ctx.exception.rule_id)

        with self.assertRaises(PolicyRefusedError):
            query_gcp(path="cloudbilling.googleapis.com/v1/services", auth_mode="broker", environ={})

        with self.assertRaises(InvalidQueryError):
            query_gcp(path="https://cloudbilling.googleapis.com/v1/services", auth_mode="adc", environ={})

    def test_disallowed_host_path_method_and_post_refused(self):
        cases = [
            ("GET", "iam.googleapis.com/v1/projects/demo-proj/serviceAccounts", None),
            ("GET", "storage.googleapis.com/storage/v1/b", None),
            ("GET", "container.googleapis.com/v1/projects/demo-proj/locations/-/operations", None),
            ("DELETE", "cloudbilling.googleapis.com/v1/services", None),
            ("POST", "cloudbilling.googleapis.com/v1/services", {}),
            ("POST", "bigquery.googleapis.com/bigquery/v2/projects/demo-proj/jobs", {"queryName": "x", "parameters": {}, "requestId": "a" * 16}),
            ("POST", "logging.googleapis.com/v2/entries:list", {"resourceNames": ["folders/123"]}),
            ("GET", "logging.googleapis.com/v2/projects/demo-proj/sinks/../logs", None),
        ]
        for method, path, body in cases:
            with self.subTest(method=method, path=path):
                with self.assertRaises(PolicyRefusedError):
                    query_gcp(path=path, method=method, body=body, auth_mode="adc", environ={})

    def test_adc_mode_sends_user_project_projects_cluster_and_never_logs_token(self):
        seen_headers: dict[str, str] = {}
        seen_urls: list[str] = []
        sentinel_tok = "unit-test-bearer-marker-do-not-emit"

        def runner(argv, timeout):
            return 0, sentinel_tok.encode("utf-8"), b"", 2

        class FakeSession:
            max_redirects = 5

            def get(self, url, *, headers, timeout, allow_redirects):
                self.assert_no_redirect = allow_redirects is False
                seen_urls.append(url)
                seen_headers.update(headers)
                raw = {
                    "clusters": [
                        {"name": "c1", "location": "us-central1", "status": "RUNNING", "id": "1", "masterAuth": {"ca": "X"}, "endpoint": "1.2.3.4"}
                    ]
                }
                return SimpleNamespace(status_code=200, content=json.dumps(raw).encode("utf-8"))

        with tempfile.TemporaryDirectory() as tmp:
            res = query_gcp(
                path="container.googleapis.com/v1/projects/demo-proj/locations/-/clusters",
                project="demo-proj",
                auth_mode="adc",
                cache_dir=tmp,
                runner=runner,
                adc_session_factory=FakeSession,
            )
            self.assertEqual("demo-proj", seen_headers["x-goog-user-project"])
            self.assertIn("fields=", seen_urls[0])
            self.assertTrue(res["receipt"].get("timestamp"))
            self.assertEqual({"clusters": [{"name": "c1", "location": "us-central1", "status": "RUNNING", "id": "1"}]}, res["data"])
            serialized = json.dumps(res)
            self.assertNotIn(sentinel_tok, serialized)
            for fpath in Path(tmp).rglob("*"):
                if fpath.is_file():
                    self.assertNotIn(sentinel_tok, fpath.read_text(encoding="utf-8"))

    def test_broker_mode_and_logging_entries_list_post(self):
        posted: list[tuple[str, object]] = []

        class FakeBroker:
            def post(self, url, *, json, timeout):
                posted.append((url, json))
                return SimpleNamespace(status_code=200, content=b'{"entries":[]}')

        res = query_gcp(
            path="logging.googleapis.com/v2/entries:list",
            method="POST",
            body={"resourceNames": ["projects/demo-proj"], "pageSize": 5},
            auth_mode="auto",
            environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
            broker_session_factory=FakeBroker,
        )
        self.assertEqual(200, res["status_code"])
        self.assertEqual("broker", res["auth_mode"])
        self.assertIn("receipt_bundle", res)
        self.assertNotIn("googleapis", json.dumps(res["receipt_bundle"]))
        self.assertEqual(res["receipt_bundle"]["receipts"][0]["stdout_sha256"],
                         hashlib.sha256(b'{"entries":[]}').hexdigest())
        self.assertEqual(1, len(posted))
        self.assertEqual({"entries": []}, res["data"])

        with tempfile.TemporaryDirectory() as tmp:
            code_file = Path(tmp) / "body.json"
            code_file.write_text(json.dumps({"resourceNames": ["projects/demo-proj"]}), encoding="utf-8")
            res_file = query_gcp(
                path="logging.googleapis.com/v2/entries:list",
                method="POST",
                body_file=str(code_file),
                auth_mode="broker",
                environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
                broker_session_factory=FakeBroker,
            )
            self.assertEqual(200, res_file["status_code"])

    def test_partial_http_response_has_no_digest(self):
        response = SimpleNamespace(status_code=206, content=b"partial")
        result = query_gcp(
            path="logging.googleapis.com/v2/projects/demo-proj/sinks",
            auth_mode="broker", environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
            broker_session_factory=lambda: SimpleNamespace(get=lambda url, timeout: response),
        )
        self.assertEqual(result["receipt"]["stdout_sha256"], "")

    def test_new_metadata_get_routes_allowed(self):
        for path, expected_rule in (
            ("gkebackup.googleapis.com/v1/projects/demo-proj/locations/-/backupPlans", api_policy.GKEBACKUP_BACKUP_PLANS_LIST_RULE),
            ("logging.googleapis.com/v2/projects/demo-proj/sinks", api_policy.LOGGING_SINKS_LIST_RULE),
            ("compute.googleapis.com/compute/v1/projects/demo-proj/regions/us-central1/commitments", api_policy.COMPUTE_COMMITMENTS_LIST_RULE),
            ("containeranalysis.googleapis.com/v1/projects/demo-proj/occurrences", api_policy.CONTAINERANALYSIS_OCCURRENCES_LIST_RULE),
        ):
            with self.subTest(path=path):
                res = query_gcp(
                    path=path,
                    auth_mode="broker",
                    environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
                    broker_session_factory=lambda: SimpleNamespace(get=lambda url, timeout: SimpleNamespace(status_code=200, content=b"{}")),
                )
                self.assertEqual(expected_rule, res["rule_id"])


class AnalyzerTest(unittest.TestCase):
    def test_helpers_percentile_and_parse_k8s_qty(self):
        self.assertIsNone(percentile([], 95))
        self.assertAlmostEqual(5.0, percentile([5], 95))
        self.assertAlmostEqual(9.55, percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 95))
        self.assertAlmostEqual(0.5, parse_k8s_qty("500m"))
        self.assertAlmostEqual(2.0, parse_k8s_qty("2"))
        self.assertAlmostEqual(0.5, parse_k8s_qty("512Mi"))
        self.assertAlmostEqual(2.0, parse_k8s_qty("2Gi"))
        self.assertAlmostEqual(1.0, parse_k8s_qty("1024Mi"))
        self.assertAlmostEqual(0.0, parse_k8s_qty(""))
        self.assertAlmostEqual(1.0, parse_k8s_qty(1024 ** 3, kind="memory"))

    def test_sandbox_executes_valid_analysis_and_returns_result(self):
        code = (
            "cpus = [parse_k8s_qty(r['cpu']) for r in data]\n"
            "mems = [parse_k8s_qty(r['mem']) for r in data]\n"
            "result = {'total_cpu': sum(cpus), 'p95_mem': percentile(mems, 95), 'mean_cpu': statistics.mean(cpus)}\n"
        )
        res = run_analysis(code=code, data=[{"cpu": "500m", "mem": "512Mi"}, {"cpu": "1500m", "mem": "1536Mi"}])
        self.assertEqual(ANALYSIS_SCHEMA, res["schema"])
        self.assertEqual(analyzer.STATUS_OK, res["status"])
        self.assertAlmostEqual(2.0, res["result"]["total_cpu"])
        self.assertAlmostEqual(1.0, res["result"]["mean_cpu"])
        self.assertAlmostEqual(1.45, res["result"]["p95_mem"])

    def test_sandbox_refuses_disallowed_ast_with_exit_3(self):
        bad_snippets = [
            "import os",
            "from sys import exit",
            "().__class__.__base__.__subclasses__()",
            "open('/etc/passwd')",
            "exec('1+1')",
            "eval('1+1')",
            "compile('1', 'x', 'eval')",
            "__import__('os')",
            "getattr(data, '__class__')",
            "setattr(data, 'x', 1)",
            "globals()",
            "locals()",
            "'{0.__class__}'.format(())",
            "class X: pass",
        ]
        for snippet in bad_snippets:
            with self.subTest(snippet=snippet):
                code, out, _ = _run_cli(["analyze", "--code", snippet, "--input", "-"], stdin_text="[]")
                self.assertEqual(EXIT_POLICY_REFUSED, code)
                parsed = json.loads(out)
                self.assertEqual(analyzer.STATUS_REFUSED, parsed["status"])

    def test_sandbox_enforces_timeout(self):
        res = run_analysis(code="while True:\n    pass\n", data=[], timeout_seconds=1.0)
        self.assertEqual(analyzer.STATUS_TIMEOUT, res["status"])

    def test_sandbox_expression_and_code_file_and_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            code_file = Path(tmp) / "calc.py"
            code_file.write_text(
                "counts = dict(collections.Counter(data))\n"
                "result = {'counts': counts, 'sqrt': math.sqrt(9), 'dec': decimal.Decimal('1.25'), "
                "'re_ok': bool(re.match(r'^a', 'abc'))}\n",
                encoding="utf-8",
            )
            data_file = Path(tmp) / "in.json"
            data_file.write_text(json.dumps(["x", "y", "x"]), encoding="utf-8")
            code, out, _ = _run_cli(["analyze", "--code", f"@{code_file}", "--input", str(data_file)])
            self.assertEqual(EXIT_OK, code)
            parsed = json.loads(out)
            self.assertEqual({"x": 2, "y": 1}, parsed["result"]["counts"])
            self.assertEqual(3.0, parsed["result"]["sqrt"])
            self.assertEqual(1.25, parsed["result"]["dec"])
            self.assertTrue(parsed["result"]["re_ok"])

        one = run_analysis(code="len(data) * 2", data=[1, 2, 3])
        self.assertEqual(6, one["result"])

        too_big = run_analysis(code="result = 'x' * 2000", data=[], max_bytes=256)
        self.assertEqual(analyzer.STATUS_ERROR, too_big["status"])


class PricingTest(unittest.TestCase):
    def test_autopilot_ratio_padding(self):
        low_mem = pad_autopilot_ratio(2.0, 0.5)
        self.assertTrue(low_mem["padded"])
        self.assertEqual(2.0, low_mem["billed_memory_gib"])
        self.assertEqual(1.5, low_mem["memory_padded_gib"])

        high_mem = pad_autopilot_ratio(1.0, 13.0)
        self.assertTrue(high_mem["padded"])
        self.assertEqual(2.0, high_mem["billed_cpu_cores"])

        balanced = pad_autopilot_ratio(2.0, 8.0)
        self.assertFalse(balanced["padded"])

    def test_standard_autopilot_spot_and_extended_channel(self):
        std_od = estimate_price(cpu_cores=4, memory_gib=16, mode="standard", tier="on-demand", offline=True)
        std_spot = estimate_price(cpu_cores=4, memory_gib=16, mode="standard", tier="spot", offline=True)
        ap_od = estimate_price(cpu_cores=1, memory_gib=13, mode="autopilot", tier="on-demand", offline=True)
        ext = estimate_price(cpu_cores=4, memory_gib=16, release_channel="extended", clusters=2, offline=True)

        self.assertEqual("USD", std_od["currency"])
        self.assertGreater(std_od["monthly_usd"], std_spot["monthly_usd"])
        self.assertTrue(ap_od["breakdown"]["autopilot_ratio_padding"]["padded"])
        surcharge = calculate_extended_channel_surcharge(2)
        self.assertAlmostEqual(730.0, surcharge["monthly_usd"])
        self.assertAlmostEqual(std_od["monthly_usd"] + 730.0, ext["monthly_usd"], places=2)

    def test_fallback_when_cbp_unavailable(self):
        with mock.patch.object(pricing, "_cbp", None):
            res = estimate_price(cpu_cores=2, memory_gib=8, region="us-east4")
        self.assertEqual(pricing.FALLBACK_SOURCE_LABEL, res["source"])
        self.assertGreater(res["monthly_usd"], 0)


class KnowledgeTest(unittest.TestCase):
    def test_ssrf_url_validation(self):
        self.assertTrue(knowledge.validate_knowledge_url(knowledge.DEFAULT_GKE_BULLETIN_FEED_URL).startswith("https://"))
        for bad in (
            "http://cloud.google.com/feeds/x.xml",
            "https://evil.example.com/feed.xml",
            "https://169.254.169.254/computeMetadata/v1/",
            "https://cloud.google.com:8443/feed.xml",
            "https://user:val@cloud.google.com/feed.xml",
        ):
            with self.subTest(url=bad):
                with self.assertRaises(PolicyRefusedError):
                    knowledge.validate_knowledge_url(bad)

    def test_bulletin_rss_and_atom_and_openvex_and_tf_and_crd(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rss = tmp_path / "b.xml"
            rss.write_text(
                "<rss><channel><item><title>GCP-2026-001 Critical</title>"
                "<link>https://cloud.google.com/b/1</link>"
                "<description>Fixes CVE-2026-12345 in kubelet</description></item></channel></rss>",
                encoding="utf-8",
            )
            b_res = query_knowledge(kind="bulletin", input_file=str(rss), query="CVE-2026-12345")
            self.assertEqual(1, b_res["count"])
            self.assertTrue(b_res["receipts"][0].get("timestamp"))
            # Don't import the digest of an arbitrary caller-written input as live evidence.
            self.assertIn("receipt_bundle", b_res)
            self.assertEqual(b_res["receipt_bundle"]["receipts"], [])
            self.assertEqual(b_res["receipt_bundle"]["omitted"], 1)
            self.assertEqual(["CVE-2026-12345"], b_res["items"][0]["cves"])

            vex = tmp_path / "v.json"
            vex.write_text(
                json.dumps(
                    {
                        "@id": "https://example.org/vex/1",
                        "author": "Security Team",
                        "statements": [
                            {"vulnerability": {"name": "CVE-2026-12345"}, "status": "not_affected", "justification": "vulnerable_code_not_present", "products": [{"@id": "pkg:oci/app"}]},
                            {"vulnerability": {"name": "CVE-2026-99999"}, "status": "fixed", "products": [{"@id": "pkg:oci/other"}]},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            v_res = query_knowledge(kind="openvex", input_file=str(vex), query="not_affected")
            self.assertEqual(1, v_res["count"])
            self.assertEqual({"not_affected": 1, "fixed": 1}, v_res["metadata"]["by_status"])

            tf = tmp_path / "tf.json"
            tf.write_text(
                json.dumps(
                    {
                        "format_version": "1.0",
                        "provider_schemas": {
                            "registry.terraform.io/hashicorp/google": {
                                "resource_schemas": {
                                    "google_container_cluster": {
                                        "version": 2,
                                        "block": {
                                            "attributes": {
                                                "name": {"type": "string", "required": True, "force_new": True},
                                                "location": {"type": "string", "optional": True, "description": "Changing this forces a new resource."},
                                                "description": {"type": "string", "optional": True},
                                            },
                                            "block_types": {
                                                "node_config": {
                                                    "block": {
                                                        "attributes": {
                                                            "machine_type": {"type": "string", "requires_replace": True}
                                                        }
                                                    }
                                                }
                                            },
                                        },
                                    }
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            t_res = query_knowledge(kind="tf-schema", input_file=str(tf), query="google_container_cluster")
            self.assertEqual(1, t_res["count"])
            self.assertEqual(["location", "name", "node_config.machine_type"], t_res["items"][0]["force_new_attributes"])

            crd_doc = {
                "metadata": {"name": "widgets.example.io"},
                "spec": {
                    "group": "example.io",
                    "scope": "Namespaced",
                    "names": {"kind": "Widget", "plural": "widgets"},
                    "versions": [
                        {
                            "name": "v1",
                            "served": True,
                            "storage": True,
                            "schema": {
                                "openAPIV3Schema": {
                                    "type": "object",
                                    "properties": {
                                        "spec": {
                                            "type": "object",
                                            "required": ["replicas"],
                                            "properties": {
                                                "replicas": {"type": "integer", "default": 1},
                                                "region": {"type": "string", "x-kubernetes-validations": [{"rule": "self == oldSelf"}]},
                                            },
                                        }
                                    },
                                }
                            },
                        }
                    ],
                },
            }
            c_res = query_knowledge(
                kind="crd-schema",
                crd="widgets.example.io",
                query="region",
                context="ctx-a",
                cache_dir=str(tmp_path / "cache"),
                runner=lambda argv, timeout: _ok_json(crd_doc),
            )
            self.assertEqual(1, len(c_res["items"][0]["fields"]))
            self.assertTrue(c_res["items"][0]["fields"][0]["immutable"])

            # Cached second call executes no kubectl command.
            c_res2 = query_knowledge(
                kind="crd-schema",
                crd="widgets.example.io",
                query="region",
                context="ctx-a",
                cache_dir=str(tmp_path / "cache"),
                runner=lambda argv, timeout: (_ for _ in ()).throw(AssertionError("should hit cache")),
            )
            self.assertTrue(c_res2["cached"])

    def test_redirect_to_disallowed_host_refused(self):
        class FakeSession:
            def get(self, url, **kwargs):
                return SimpleNamespace(status_code=302, headers={"Location": "https://evil.example.com/x"})

        with self.assertRaises(PolicyRefusedError):
            query_knowledge(kind="bulletin", session_factory=FakeSession)

    def test_allowlisted_redirect_atom_and_html_and_json_bulletins(self):
        atom_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            "<entry><id>gcp-1</id><title>GCP-2026-010 High</title>"
            '<link href="https://docs.cloud.google.com/kubernetes-engine/docs/security-bulletins#gcp-2026-010"/>'
            "<updated>2026-12-01T00:00:00Z</updated>"
            "<summary>&lt;p&gt;Mitigates CVE-2026-54321.&lt;/p&gt;</summary></entry></feed>"
        ).encode("utf-8")
        urls_seen: list[str] = []

        class RedirectSession:
            def get(self, url, **kwargs):
                urls_seen.append(url)
                if "docs.cloud.google.com" not in url:
                    return SimpleNamespace(
                        status_code=301,
                        headers={"Location": "https://docs.cloud.google.com/feeds/gke-bulletins.xml"},
                    )
                return SimpleNamespace(status_code=200, iter_content=lambda chunk_size: [atom_xml])

        res = query_knowledge(
            kind="bulletin",
            url="https://cloud.google.com/feeds/gke-security-bulletins.xml",
            query="CVE-2026-54321",
            session_factory=RedirectSession,
        )
        self.assertEqual(2, len(urls_seen))
        self.assertGreaterEqual(knowledge._default_http_session_factory().max_redirects, 1)
        self.assertEqual(1, res["count"])
        self.assertEqual(["CVE-2026-54321"], res["items"][0]["cves"])
        self.assertEqual("high", res["items"][0]["severity"])

        html_items = knowledge.parse_bulletins(b"<h2>GCP-2026-020</h2><p>Medium CVE-2026-22222</p>")
        self.assertEqual(["CVE-2026-22222"], html_items[0]["cves"])

        json_items = knowledge.parse_bulletins(json.dumps({"bulletins": [{"id": "b1", "cves": ["CVE-2026-33333"]}]}).encode("utf-8"))
        self.assertEqual(1, len(json_items))


class CliExitCodeTest(unittest.TestCase):
    def test_invalid_args_and_price_ok(self):
        code, _, _ = _run_cli(["k8s"])
        self.assertEqual(EXIT_INVALID_ARGS, code)

        code, out, _ = _run_cli(["price", "--cpu-cores", "2", "--memory-gib", "8", "--offline"])
        self.assertEqual(EXIT_OK, code)
        self.assertIn("monthly_usd", json.loads(out))

        code, out, _ = _run_cli(["gcp", "--path", "storage.googleapis.com/storage/v1/b", "--auth-mode", "adc"])
        self.assertEqual(EXIT_POLICY_REFUSED, code)
        self.assertEqual("refused", json.loads(out)["status"])

    def test_k8s_all_clusters_failed_returns_exit_error(self):
        with mock.patch("agentic.fleet_query.cli.query_k8s", return_value={"clusters_total": 1, "clusters_succeeded": 0, "clusters_failed": 1}):
            code, _, _ = _run_cli(["k8s", "--resource", "nodes", "--contexts", "bad"])
        self.assertEqual(EXIT_ERROR, code)


    def test_k8s_extract_path_dotted_keys_and_numeric_segment(self):
        from agentic.fleet_query.k8s import extract_path, parse_dot_path

        obj = {
            "metadata": {"labels": {"app.kubernetes.io/version": "v1.21.3", "app": "cm"}},
            "spec": {"containers": [{"image": "quay.io/jetstack/cert-manager:v1.21.3"}]},
        }
        ok, val, _ = extract_path(obj, parse_dot_path("metadata.labels.app.kubernetes.io/version"))
        self.assertTrue(ok)
        self.assertEqual("v1.21.3", val)
        ok_i, val_i, _ = extract_path(obj, parse_dot_path("spec.containers.0.image"))
        self.assertTrue(ok_i)
        self.assertEqual("quay.io/jetstack/cert-manager:v1.21.3", val_i)
        ok_m, _, _ = extract_path(obj, parse_dot_path("metadata.labels.missing.key"))
        self.assertFalse(ok_m)

    def test_k8s_discover_resource_with_group_qualifier(self):
        from agentic.fleet_query.k8s import ClusterTarget, _discover_resource_via_kubectl

        sample = b"applications   app,apps   argoproj.io/v1alpha1   true   Application\n"
        spec, _, err = _discover_resource_via_kubectl(
            ClusterTarget(name="c1", context="ctx1"),
            "applications.argoproj.io",
            10.0,
            lambda argv, t: (0, sample, b"", 5),
        )
        self.assertEqual("", err)
        assert spec is not None
        self.assertEqual(("applications", "argoproj.io", "v1alpha1", True), (spec.plural, spec.group, spec.version, spec.namespaced))
        spec_miss, _, _ = _discover_resource_via_kubectl(
            ClusterTarget(name="c1", context="ctx1"),
            "applications.other.io",
            10.0,
            lambda argv, t: (0, sample, b"", 5),
        )
        self.assertIsNone(spec_miss)

    def test_knowledge_sandbox_fetch_bounded_timeout(self):
        from agentic.fleet_query import FleetQueryError

        gate = threading.Event()

        class SlowSession:
            def get(self, url, **kwargs):
                gate.wait(5.0)
                raise AssertionError("should have timed out first")

        with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_URL": "http://proxy:8765"}):
            with mock.patch.object(knowledge, "SANDBOX_FETCH_BUDGET_SECONDS", 0.05):
                with self.assertRaises(FleetQueryError) as ctx:
                    knowledge._session_get_bounded(SlowSession(), "https://docs.cloud.google.com/x", timeout_seconds=30.0, custom_session=False)
        gate.set()
        self.assertIn("developer_knowledge", str(ctx.exception))

    def test_analyzer_re_short_flags_and_finditer(self):
        from agentic.fleet_query import analyzer

        res = analyzer.run_analysis(
            code=(
                'parts = re.split(r"(?=^## GCP-)", data["doc"], flags=re.M | re.I); '
                'ids = [m.group(0) for m in re.finditer(r"GCP-\\d+", data["doc"], re.S)]; '
                'result = {"parts": [p for p in parts if p], "ids": ids}'
            ),
            data={"doc": "## gcp-1\na\n## GCP-2\nb"},
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(res["result"]["parts"]), 2)
        self.assertEqual(res["result"]["ids"], ["GCP-2"])


class ScalePhase1Test(unittest.TestCase):
    def test_cache_sharding_flat_fallback_fsync_and_prune(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            flat_cache = FileTTLCache(tmp, default_ttl_seconds=60.0, sharded=False, clock=lambda: now[0])
            k_flat = flat_cache.make_key("ns", {"id": "legacy"})
            flat_cache.set(k_flat, {"legacy": True})
            self.assertTrue((Path(tmp) / f"{k_flat}.json").is_file())

            with mock.patch("os.fsync") as mock_fsync:
                sharded = FileTTLCache(tmp, default_ttl_seconds=60.0, fsync=False, sharded=True, clock=lambda: now[0])
                # Reads existing flat file via fallback.
                self.assertEqual((True, {"legacy": True}), sharded.get(k_flat))
                # Writing migrates to sharded path without fsync and removes stale flat file.
                sharded.set(k_flat, {"legacy": False})
                self.assertFalse(mock_fsync.called)
                self.assertTrue((Path(tmp) / k_flat[:2] / f"{k_flat}.json").is_file())
                self.assertFalse((Path(tmp) / f"{k_flat}.json").exists())
                self.assertEqual((True, {"legacy": False}), sharded.get(k_flat))

            with mock.patch("os.fsync") as mock_fsync:
                synced = FileTTLCache(tmp, default_ttl_seconds=60.0, fsync=True, clock=lambda: now[0])
                synced.set(synced.make_key("ns", {"id": "sync"}), {"ok": 1})
                self.assertTrue(mock_fsync.called)

        # Prune evicts expired entries first, then oldest mtime, for max_entries and max_bytes.
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            cache = FileTTLCache(tmp, default_ttl_seconds=100.0, max_entries=2, clock=lambda: now[0])
            k_exp = cache.make_key("ns", {"i": 0})
            k_old = cache.make_key("ns", {"i": 1})
            k_mid = cache.make_key("ns", {"i": 2})
            k_new = cache.make_key("ns", {"i": 3})
            cache.set(k_exp, "expired", ttl_seconds=10.0)
            cache.set(k_old, "old", ttl_seconds=500.0)
            # Advance past k_exp TTL before adding k_mid, k_new.
            now[0] = 1050.0
            cache.set(k_mid, "mid", ttl_seconds=500.0)
            cache.set(k_new, "new", ttl_seconds=500.0)
            # Set explicit mtimes so k_old is strictly oldest.
            for key, mtime in ((k_old, 100.0), (k_mid, 200.0), (k_new, 300.0)):
                p = Path(tmp) / key[:2] / f"{key}.json"
                if p.is_file():
                    os.utime(p, (mtime, mtime))
            cache.prune()
            self.assertEqual((False, None), cache.get(k_exp))
            self.assertEqual((False, None), cache.get(k_old))
            self.assertEqual((True, "mid"), cache.get(k_mid))
            self.assertEqual((True, "new"), cache.get(k_new))
            # Empty shard directories cleaned up (only k_mid/k_new shard dirs remain).
            self.assertEqual(set(os.listdir(tmp)), {k_mid[:2], k_new[:2]})

        # max_bytes eviction.
        with tempfile.TemporaryDirectory() as tmp:
            cache = FileTTLCache(tmp, default_ttl_seconds=300.0, max_entries=100, max_bytes=300)
            k1 = cache.make_key("b", 1)
            k2 = cache.make_key("b", 2)
            cache.set(k1, "x" * 180)
            cache.set(k2, "y" * 180)
            os.utime(Path(tmp) / k1[:2] / f"{k1}.json", (10.0, 10.0))
            os.utime(Path(tmp) / k2[:2] / f"{k2}.json", (20.0, 20.0))
            removed = cache.prune()
            self.assertGreaterEqual(removed, 1)
            self.assertEqual((False, None), cache.get(k1))
            self.assertEqual((True, "y" * 180), cache.get(k2))

    def test_discovery_load_clusters_file_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            # Newline-delimited with comments and blanks.
            nl = tp / "clusters.txt"
            nl.write_text("# comment\n\nctx-1\nproj-a/us-central1/c1\nctx-1\n", encoding="utf-8")
            got_nl = discovery.load_clusters_file(str(nl))
            self.assertEqual(["ctx-1", "gke_proj-a_us-central1_c1"], [t.context for t in got_nl])

            # JSON list of strings and objects with labels.
            jl = tp / "clusters.json"
            jl.write_text(
                json.dumps([
                    "ctx-str",
                    {"projectId": "proj-b", "location": "us-east1-b", "clusterName": "c2", "labels": {"env": "prod"}},
                    {"context": "ctx-obj", "project": "proj-c", "resourceLabels": {"tier": "core"}},
                ]),
                encoding="utf-8",
            )
            got_jl = discovery.load_clusters_file(str(jl))
            self.assertEqual(["ctx-str", "gke_proj-b_us-east1-b_c2", "ctx-obj"], [t.context for t in got_jl])
            self.assertEqual((("env", "prod"),), got_jl[1].labels)
            self.assertEqual((("tier", "core"),), got_jl[2].labels)

            # scope-clusters.json.gz
            gz = tp / "scope-clusters.json.gz"
            gz_payload = {
                "proj-a": {"at": "2026-12-20T00:00:00Z", "clusters": [["us-central1", "c1"]]},
                "proj-b": {"at": "2026-12-20T00:00:00Z", "clusters": [["europe-west1", "c9"]]},
            }
            gz.write_bytes(gzip.compress(json.dumps(gz_payload).encode("utf-8")))
            got_gz = discovery.load_clusters_file(str(gz))
            self.assertEqual(
                ["gke_proj-a_us-central1_c1", "gke_proj-b_europe-west1_c9"],
                [t.context for t in got_gz],
            )

            # Stdin '-'
            fake_stdin = SimpleNamespace(buffer=io.BytesIO(b"stdin-ctx-1\nstdin-ctx-2\n"))
            with mock.patch("sys.stdin", fake_stdin):
                got_stdin = discovery.load_clusters_file("-")
            self.assertEqual(["stdin-ctx-1", "stdin-ctx-2"], [t.context for t in got_stdin])

    def test_discovery_scope_filter_shard_paginate_and_projects(self):
        import fleet_scope_targets

        fake_scope = fleet_scope_targets.ScopeClusters(
            source=fleet_scope_targets.SOURCE_RESOLVED_SCOPE,
            projects=(
                fleet_scope_targets.ProjectClusters("proj-a", fleet_scope_targets.STATUS_LISTED, (("proj-a", "us-central1", "c1"),)),
                fleet_scope_targets.ProjectClusters("proj-b", fleet_scope_targets.STATUS_UNREAD, None, reason="denied"),
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            scope_path = Path(tmp) / "resolved-scope.json"
            scope_path.write_text("{}", encoding="utf-8")
            with mock.patch.object(fleet_scope_targets, "list_scope_clusters", return_value=fake_scope) as m_list:
                targets = discovery.discover_scope_targets(scope_file=str(scope_path))
                self.assertTrue(m_list.called)
            self.assertEqual(["gke_proj-a_us-central1_c1"], [t.context for t in targets])

        sample_targets = [
            discovery.ClusterTarget("a", "gke_foo_us-central1-a_prod-1", "foo", "us-central1-a", "prod-1", (("env", "prod"),)),
            discovery.ClusterTarget("b", "gke_foo_us-east1_dev-1", "foo", "us-east1", "dev-1", (("env", "dev"),)),
            discovery.ClusterTarget("c", "gke_bar_us-central1_prod-2", "bar", "us-central1", "prod-2", (("env", "prod"),)),
        ]
        filtered = discovery.filter_targets(sample_targets, clusters_matching=("*prod*",), cohort="project=foo,region=us-central1,env=prod")
        self.assertEqual(["gke_foo_us-central1-a_prod-1"], [t.context for t in filtered])
        with self.assertRaises(InvalidQueryError):
            discovery.filter_targets(sample_targets, cohort="noequals")

        # Deterministic disjoint sharding.
        many = [discovery.parse_context_name(f"ctx-{i:04d}") for i in range(100)]
        shards = [discovery.shard_targets(many, f"{k}/5") for k in range(5)]
        self.assertEqual(shards[0], discovery.shard_targets(many, "0/5"))
        all_sharded = [t.context for s in shards for t in s]
        self.assertEqual(100, len(all_sharded))
        self.assertEqual(100, len(set(all_sharded)))
        for bad in ("5/5", "-1/3", "0/0", "bad"):
            with self.assertRaises(InvalidQueryError):
                discovery.shard_targets(many, bad)

        # Pagination over sorted contexts.
        unsorted = list(reversed(many[:11]))
        seen: list[str] = []
        cursor = ""
        pages = 0
        while True:
            page, cursor = discovery.paginate_targets(unsorted, cursor=cursor, page_clusters=4)
            seen.extend(t.context for t in page)
            pages += 1
            if not cursor:
                break
        self.assertEqual(3, pages)
        self.assertEqual([f"ctx-{i:04d}" for i in range(11)], seen)

        # Multi-project discovery with per-project cache and partial failure.
        calls: list[str] = []
        fail_b = [True]

        def runner(argv, timeout):
            proj = [a.split("=", 1)[1] for a in argv if a.startswith("--project=")][0]
            calls.append(proj)
            if proj == "proj-b" and fail_b[0]:
                return 1, b"", b"permission denied", 2
            return _ok_json([{"name": f"{proj}-c1", "location": "us-central1"}])

        with tempfile.TemporaryDirectory() as tmp:
            inc1, exc1, rec1, err1 = discovery.discover_projects_clusters(
                ["proj-a", "proj-b"], exclude=["proj-a/us-central1/proj-a-c1"], max_workers=2, cache_dir=tmp, runner=runner
            )
            self.assertEqual([], inc1)
            self.assertEqual(["proj-a/us-central1/proj-a-c1"], exc1)
            self.assertEqual(1, len(err1))
            self.assertEqual("proj-b", err1[0]["project"])

            fail_b[0] = False
            calls.clear()
            inc2, exc2, _rec2, err2 = discovery.discover_projects_clusters(
                ["proj-a", "proj-b"], max_workers=2, cache_dir=tmp, runner=runner
            )
            self.assertEqual(["proj-b"], calls)
            self.assertEqual([], err2)
            self.assertEqual([], exc2)
            self.assertEqual(["gke_proj-a_us-central1_proj-a-c1", "gke_proj-b_us-central1_proj-b-c1"], [t.context for t in inc2])

    def test_k8s_per_cluster_cache_resource_cache_and_404_fallback(self):
        fail_b = [True]
        pod_calls: list[str] = []
        disc_calls: list[str] = []

        def runner(argv, timeout):
            ctx = argv[1].split("=", 1)[1]
            if "api-resources" in argv:
                disc_calls.append(ctx)
                if ctx == "ctx-old":
                    return 0, b"widgets wdg example.io/v1beta1 true Widget\n", b"", 1
                return 0, b"widgets wdg example.io/v1alpha1 true Widget\n", b"", 1
            pod_calls.append(f"{ctx}:{argv[-1]}")
            if ctx == "ctx-b" and fail_b[0]:
                return 1, b"", b"boom", 1
            if ctx == "ctx-old" and "v1alpha1" in argv[-1]:
                return 1, b"", b"Error from server (NotFound): 404 the server could not find the requested resource", 1
            return _ok_json({"kind": "WidgetList", "items": [{"metadata": {"name": f"w-{ctx}"}}]})

        with tempfile.TemporaryDirectory() as tmp:
            r1 = query_k8s(
                resource="widgets",
                contexts=["ctx-a", "ctx-b"],
                field_selector="metadata.name!=skip",
                resource_version="0",
                max_workers=1,
                cache_dir=tmp,
                runner=runner,
            )
            self.assertEqual(1, r1["clusters_succeeded"])
            self.assertEqual(1, r1["clusters_failed"])
            # api-resources cached after ctx-a, not repeated for ctx-b.
            self.assertEqual(["ctx-a"], disc_calls)
            self.assertIn("fieldSelector=", pod_calls[0])
            self.assertIn("resourceVersion=0", pod_calls[0])

            # Second run hits per-cluster cache for ctx-a and only queries ctx-b.
            fail_b[0] = False
            pod_calls.clear()
            disc_calls.clear()
            r2 = query_k8s(
                resource="widgets",
                contexts=["ctx-a", "ctx-b"],
                field_selector="metadata.name!=skip",
                resource_version="0",
                max_workers=1,
                cache_dir=tmp,
                runner=runner,
            )
            self.assertEqual(2, r2["clusters_succeeded"])
            self.assertEqual(1, r2["aggregates"]["cache_hits"])
            self.assertEqual(1, r2["aggregates"]["cache_misses"])
            self.assertEqual([], disc_calls)
            self.assertEqual(1, len(pod_calls))
            self.assertTrue(pod_calls[0].startswith("ctx-b:"))

            # Third cluster with v1beta1 hits cached v1alpha1 -> 404 -> falls back to per-cluster discovery.
            r3 = query_k8s(resource="widgets", contexts=["ctx-old"], cache_dir=tmp, runner=runner)
            self.assertEqual(1, r3["clusters_succeeded"])
            self.assertEqual(["ctx-old"], disc_calls)
            self.assertEqual("w-ctx-old", r3["rows"][0]["name"])

    def test_k8s_broker_workers_retries_410_circuit_breaker_and_timeout(self):
        import broker_admission

        self.assertEqual(0, k8s.DEFAULT_MAX_WORKERS)
        self.assertEqual(8, k8s.resolve_max_workers(0, environ={}))
        self.assertEqual(k8s.MAX_MAX_WORKERS, k8s.resolve_max_workers(999, environ={}))
        with mock.patch.object(broker_admission, "sweep_width", return_value=5):
            self.assertEqual(5, k8s.resolve_max_workers(0, environ={"CREDENTIAL_PROXY_URL": "http://broker:8080"}))

        # Retries on 503 and 410 page loop restart (without duplicating page 1 rows).
        attempts = [0]
        sleeps: list[float] = []

        def retry_runner(argv, timeout):
            attempts[0] += 1
            raw = argv[-1]
            if attempts[0] == 1:
                return 1, b"", b"HTTP 503 ServiceUnavailable", 1
            if "continue=p2" not in raw:
                return _ok_json({"kind": "PodList", "metadata": {"continue": "p2"}, "items": [{"metadata": {"name": "a"}}]})
            if attempts[0] == 3:
                return 1, b"", b"Error from server (Expired): 410 too old to display", 1
            return _ok_json({"kind": "PodList", "metadata": {}, "items": [{"metadata": {"name": "b"}}]})

        res = query_k8s(
            resource="pods",
            contexts=["ctx-1"],
            resource_version="0",
            max_retries=2,
            sleep_fn=sleeps.append,
            runner=retry_runner,
        )
        self.assertEqual(1, res["clusters_succeeded"])
        self.assertEqual(["a", "b"], [r["name"] for r in res["rows"]])
        self.assertEqual(2, res["items_scanned"])
        self.assertEqual(2, len(sleeps))

        # Circuit breaker after 10 consecutive 429s marks remaining deferred and emits next_cursor.
        cb_calls: list[str] = []

        def cb_runner(argv, timeout):
            ctx = argv[1].split("=", 1)[1]
            cb_calls.append(ctx)
            return 1, b"", b"429 TooManyRequests RESOURCE_PRESSURE", 1

        ctxs = [f"ctx-{i:02d}" for i in range(15)]
        cb_res = query_k8s(resource="pods", contexts=ctxs, max_workers=1, max_retries=0, runner=cb_runner)
        self.assertEqual(10, len(cb_calls))
        self.assertEqual(10, cb_res["clusters_failed"])
        self.assertEqual(5, cb_res["clusters_deferred"])
        self.assertTrue(cb_res["circuit_breaker_tripped"])
        self.assertEqual("ctx-09", cb_res["next_cursor"])

        # Total timeout marks remaining deferred.
        fake_now = [100.0]

        def slow_clock_runner(argv, timeout):
            fake_now[0] += 5.0
            return _ok_json({"kind": "PodList", "items": []})

        to_res = query_k8s(
            resource="pods",
            contexts=["ctx-0", "ctx-1", "ctx-2"],
            max_workers=1,
            total_timeout_seconds=4.0,
            clock=lambda: fake_now[0],
            runner=slow_clock_runner,
        )
        self.assertEqual(1, to_res["clusters_succeeded"])
        self.assertEqual(2, to_res["clusters_deferred"])
        self.assertTrue(to_res["deadline_exceeded"])
        self.assertEqual("ctx-0", to_res["next_cursor"])

    def test_k8s_preparsed_predicates_reduction_receipts_and_cli_bounds(self):
        preds = k8s.parse_predicates(["status.restarts>=3", "metadata.labels.env in prod,stage", "metadata.name contains web"])
        item = {"metadata": {"name": "web-1", "labels": {"env": "prod"}}, "status": {"restarts": 5}}
        with mock.patch.object(k8s, "_parse_scalar_literal", side_effect=AssertionError("must not re-parse")), \
             mock.patch.object(k8s, "_parse_list_literal", side_effect=AssertionError("must not re-parse")):
            self.assertTrue(all(k8s.evaluate_predicate(p, item, {}) for p in preds))

        # row_limit_reached vs api_truncated.
        def runner_complete(argv, timeout):
            ctx = argv[1].split("=", 1)[1]
            if ctx == "ctx-empty":
                return _ok_json({"kind": "PodList", "items": []})
            return _ok_json({
                "kind": "PodList",
                "items": [{"metadata": {"name": f"{ctx}-{i}", "labels": {"g": f"g{i}"}}} for i in range(4)],
            })

        lim = query_k8s(resource="pods", contexts=["ctx-a", "ctx-b"], limit=3, runner=runner_complete)
        self.assertEqual(3, len(lim["rows"]))
        self.assertTrue(lim["row_limit_reached"])
        self.assertFalse(lim["api_truncated"])
        self.assertFalse(lim["truncated"])

        # Balanced deterministic sample across matching clusters.
        samp = query_k8s(resource="pods", contexts=["ctx-b", "ctx-a", "ctx-empty"], sample=4, runner=runner_complete)
        self.assertEqual(["ctx-a", "ctx-b", "ctx-a", "ctx-b"], [r["cluster"] for r in samp["rows"]])
        self.assertTrue(samp["row_limit_reached"])
        self.assertFalse(samp["truncated"])

        # Summary & count & receipt_summary & receipts-out & auto-omit > 100 receipts.
        many_ctxs = [f"c-{i:03d}" for i in range(105)]
        with tempfile.TemporaryDirectory() as tmp:
            rec_file = Path(tmp) / "receipts.json"
            sum_res = query_k8s(
                resource="pods",
                contexts=many_ctxs,
                group_by="metadata.labels.g",
                summary=True,
                receipts_out=str(rec_file),
                runner=runner_complete,
            )
            self.assertNotIn("rows", sum_res)
            self.assertNotIn("receipts", sum_res)
            self.assertTrue(sum_res["receipts_omitted"])
            self.assertEqual(105, sum_res["receipt_summary"]["count"])
            self.assertEqual(105, sum_res["receipt_summary"]["ok"])
            self.assertEqual(0, sum_res["receipt_summary"]["failed"])
            self.assertEqual(64, len(sum_res["receipt_summary"]["sha256"]))
            self.assertEqual(105, len(json.loads(rec_file.read_text(encoding="utf-8"))))
            # Default top=50 in summary mode.
            self.assertEqual(50, len(sum_res["aggregates"]["by_cluster"]))
            self.assertTrue(sum_res["aggregates"]["by_cluster_truncated"])

            cnt_res = query_k8s(resource="pods", contexts=["ctx-a"], group_by="metadata.labels.g", count=True, runner=runner_complete)
            self.assertNotIn("by_cluster", cnt_res["aggregates"])
            self.assertEqual(4, cnt_res["aggregates"]["total"])
            self.assertIn("by_group", cnt_res["aggregates"])

            nz_res = query_k8s(resource="pods", contexts=["ctx-a", "ctx-empty"], only_nonzero=True, runner=runner_complete)
            self.assertEqual({"ctx-a": 4}, nz_res["aggregates"]["by_cluster"])

            # >100 receipts omitted by default even without --summary; included with --include-receipts.
            big_res = query_k8s(resource="pods", contexts=many_ctxs, limit=1, runner=runner_complete)
            self.assertNotIn("receipts", big_res)
            inc_res = query_k8s(resource="pods", contexts=many_ctxs, limit=1, include_receipts=True, runner=runner_complete)
            self.assertEqual(105, len(inc_res["receipts"]))

            # CLI --out, --max-output-bytes, and auto-compact.
            out_file = Path(tmp) / "full.json"
            with mock.patch(
                "agentic.fleet_query.cli.query_k8s",
                side_effect=lambda **kw: query_k8s(**{**kw, "runner": runner_complete}),
            ) as w_qk:
                code, stdout, stderr = _run_cli([
                    "k8s", "--resource", "pods", "--contexts", ",".join(many_ctxs[:55]),
                    "--out", str(out_file),
                ])
                self.assertEqual(EXIT_OK, code, stdout + stderr)
                self.assertTrue(w_qk.call_args.kwargs["auto_total_timeout"])
            parsed_out = json.loads(stdout)
            self.assertEqual(1, len(stdout.strip().splitlines()))
            self.assertNotIn("rows", parsed_out)
            self.assertEqual(str(out_file), parsed_out["output_file"])
            self.assertEqual(hashlib.sha256(out_file.read_bytes()).hexdigest(), parsed_out["output_sha256"])

            # --clusters-file + --cohort + --shard + --page-clusters via CLI.
            cf = Path(tmp) / "fleet.txt"
            cf.write_text("\n".join(f"proj-a/us-central1/c{i:02d}" for i in range(10)) + "\n", encoding="utf-8")
            with mock.patch(
                "agentic.fleet_query.cli.query_k8s",
                side_effect=lambda **kw: query_k8s(**{**kw, "runner": runner_complete}),
            ):
                code, stdout, stderr = _run_cli([
                    "k8s", "--resource", "pods", "--clusters-file", str(cf),
                    "--cohort", "project=proj-a,region=us-central1",
                    "--page-clusters", "3", "--summary",
                ])
            self.assertEqual(EXIT_OK, code, stdout + stderr)
            paged_cli = json.loads(stdout)
            self.assertEqual(3, paged_cli["clusters_total"])
            self.assertTrue(paged_cli["next_cursor"])

            # Summary and limited per-cluster cache entries do not poison full reads.
            cdir = Path(tmp) / "iso-cache"
            s_only = query_k8s(resource="pods", contexts=["ctx-a"], summary=True, cache_dir=str(cdir), runner=runner_complete)
            self.assertNotIn("rows", s_only)
            l_only = query_k8s(resource="pods", contexts=["ctx-a"], limit=1, cache_dir=str(cdir), runner=runner_complete)
            self.assertEqual(1, len(l_only["rows"]))
            full_after = query_k8s(resource="pods", contexts=["ctx-a"], cache_dir=str(cdir), runner=runner_complete)
            self.assertEqual(4, len(full_after["rows"]))

            # --max-output-bytes truncates stdout rows with guidance.
            def big_row_runner(argv, timeout):
                return _ok_json({"kind": "PodList", "items": [{"metadata": {"name": f"pod-{i}-" + "x" * 100}} for i in range(50)]})

            with mock.patch("agentic.fleet_query.cli.query_k8s", side_effect=lambda **kw: query_k8s(**{**kw, "runner": big_row_runner})):
                code, stdout, stderr = _run_cli([
                    "k8s", "--resource", "pods", "--contexts", "ctx-a", "--max-output-bytes", "1024",
                ])
            self.assertEqual(EXIT_OK, code, stderr)
            self.assertLessEqual(len(stdout.encode("utf-8")), 1024)
            trunc = json.loads(stdout)
            self.assertNotIn("rows", trunc)
            self.assertTrue(trunc["output_truncated"])
            self.assertIn("output_guidance", trunc)

    def test_gcp_projects_pagination_size_cap_retry_and_adc_cache(self):
        gcp.clear_adc_token_cache()
        self.assertEqual(16 * 1024 * 1024, gcp.MAX_RESPONSE_BYTES)

        # ADC token 45-min TTL cache.
        token_calls = [0]
        now = [100.0]

        def tok_runner(argv, timeout):
            token_calls[0] += 1
            return 0, f"tok-{token_calls[0]}".encode("utf-8"), b"", 1

        seen_auth: list[str] = []

        class OkSession:
            def get(self, url, *, headers, timeout, allow_redirects, stream=True):
                seen_auth.append(headers["Authorization"])
                return SimpleNamespace(status_code=200, iter_content=lambda chunk_size: [b'{"services":[]}'])

        for _ in range(2):
            query_gcp(
                path="cloudbilling.googleapis.com/v1/services",
                auth_mode="adc",
                runner=tok_runner,
                adc_session_factory=OkSession,
                clock=lambda: now[0],
            )
        self.assertEqual(1, token_calls[0])
        now[0] += 46 * 60.0
        query_gcp(
            path="cloudbilling.googleapis.com/v1/services",
            auth_mode="adc",
            runner=tok_runner,
            adc_session_factory=OkSession,
            clock=lambda: now[0],
        )
        self.assertEqual(2, token_calls[0])

        # Streaming MAX_RESPONSE_BYTES cap.
        chunks_read = [0]

        def huge_iter(chunk_size):
            for _ in range(10):
                chunks_read[0] += 1
                yield b"x" * 1024

        with mock.patch.object(gcp, "MAX_RESPONSE_BYTES", 2500):
            with self.assertRaises(gcp.FleetQueryError):
                query_gcp(
                    path="cloudbilling.googleapis.com/v1/services",
                    auth_mode="broker",
                    environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
                    broker_session_factory=lambda: SimpleNamespace(
                        get=lambda url, timeout: SimpleNamespace(status_code=200, iter_content=huge_iter)
                    ),
                )
        self.assertEqual(3, chunks_read[0])

        # Retry on 429/503 + GET pagination with max_items.
        req_count = [0]
        sleeps: list[float] = []

        class PageSession:
            def get(self, url, timeout):
                req_count[0] += 1
                if req_count[0] == 1:
                    return SimpleNamespace(status_code=429, headers={"Retry-After": "0.1"}, content=b"{}")
                if "pageToken=t2" in url:
                    return SimpleNamespace(status_code=200, content=b'{"services":[{"id":"3"},{"id":"4"}],"nextPageToken":"t3"}')
                return SimpleNamespace(status_code=200, content=b'{"services":[{"id":"1"},{"id":"2"}],"nextPageToken":"t2"}')

        paged = query_gcp(
            path="cloudbilling.googleapis.com/v1/services",
            paginate=True,
            max_pages=5,
            max_items=3,
            auth_mode="broker",
            environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
            broker_session_factory=PageSession,
            sleep_fn=sleeps.append,
        )
        self.assertEqual([{"id": "1"}, {"id": "2"}, {"id": "3"}], paged["data"]["services"])
        self.assertTrue(paged["truncated"])
        self.assertEqual(2, paged["pages_fetched"])
        self.assertEqual(1, len(sleeps))

        # Multi-project fan-out expanding {project}.
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "projects.txt"
            pfile.write_text("proj-a\nproj-b\n", encoding="utf-8")

            class MultiSession:
                def get(self, url, timeout):
                    if "proj-b" in url:
                        return SimpleNamespace(status_code=403, content=b'{"error":"denied"}')
                    return SimpleNamespace(status_code=200, content=b'{"sinks":[{"name":"s1"}]}')

            multi = query_gcp(
                path="logging.googleapis.com/v2/projects/{project}/sinks",
                projects_file=str(pfile),
                max_workers=2,
                auth_mode="broker",
                environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
                broker_session_factory=MultiSession,
            )
            self.assertEqual(2, multi["projects_total"])
            self.assertEqual(1, multi["projects_succeeded"])
            self.assertEqual(1, multi["projects_failed"])
            self.assertEqual(200, multi["status_code"])
            self.assertEqual([{"name": "s1"}], multi["results"]["proj-a"]["data"]["sinks"])

    def test_pricing_shared_sku_and_compact_region_cache(self):
        import cloud_billing_pricing as cbp

        skus = [
            *cbp.build_reference_skus_for_region("us-central1"),
            *cbp.build_reference_skus_for_region("europe-west1"),
        ]
        fetch_calls = [0]

        def fake_fetch(session, service_id):
            fetch_calls[0] += 1
            return skus if service_id == cbp.COMPUTE_ENGINE_SERVICE_ID else []

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(cbp, "resolve_catalog_service_ids", return_value=(cbp.COMPUTE_ENGINE_SERVICE_ID, cbp.KUBERNETES_ENGINE_SERVICE_ID)), \
                 mock.patch.object(cbp, "fetch_service_skus", side_effect=fake_fetch):
                r1 = estimate_price(cpu_cores=2, memory_gib=8, region="us-central1", cache_dir=tmp, session=object())
            self.assertEqual(2, fetch_calls[0])
            self.assertEqual(cbp.PRICING_SOURCE_CATALOG_LIVE, r1["source"])

            # Second region reuses the single shared SKU cache with zero live calls.
            with mock.patch.object(cbp, "fetch_service_skus", side_effect=AssertionError("should use shared SKU cache")):
                r2 = estimate_price(cpu_cores=2, memory_gib=8, region="europe-west1", cache_dir=tmp)
            self.assertEqual(cbp.PRICING_SOURCE_CATALOG_LIVE, r2["source"])
            self.assertGreater(r2["monthly_usd"], r1["monthly_usd"])

            # Verify exactly 3 cache files: 1 shared SKU file + 2 compact region rate files.
            cache_files = sorted(p for p in Path(tmp).rglob("*.json") if p.is_file())
            self.assertEqual(3, len(cache_files))
            sku_files = [p for p in cache_files if '"skus"' in p.read_text(encoding="utf-8")]
            self.assertEqual(1, len(sku_files))

            # Third call to us-central1 hits the compact region cache without calling extract_catalog_rates.
            with mock.patch.object(cbp, "extract_catalog_rates", side_effect=AssertionError("should hit region rate cache")):
                r3 = estimate_price(cpu_cores=2, memory_gib=8, region="us-central1", cache_dir=tmp)
            self.assertEqual(r1["monthly_usd"], r3["monthly_usd"])

    def test_analyzer_and_knowledge_scale_bounds(self):
        self.assertEqual(262_144, analyzer.DEFAULT_MAX_OUTPUT_BYTES)
        self.assertEqual(512 * 1024 * 1024, analyzer.CHILD_MEMORY_LIMIT_BYTES)
        self.assertEqual(100 * 1024 * 1024, knowledge.MAX_LOCAL_SCHEMA_BYTES)
        self.assertEqual(20 * 1024 * 1024, knowledge.MAX_KNOWLEDGE_BYTES)

        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "huge.json"
            big.write_text("{}", encoding="utf-8")
            fake_stat = SimpleNamespace(st_size=analyzer.MAX_INPUT_BYTES + 1, st_mode=0o100644)
            with mock.patch.object(Path, "stat", return_value=fake_stat), \
                 mock.patch.object(Path, "open", side_effect=AssertionError("must stat before reading")):
                with self.assertRaises(InvalidQueryError):
                    analyzer.load_input_arg(str(big))

            # tf-schema filters resource_schemas keys before _walk_tf_block when --query is set.
            tf = Path(tmp) / "schema.json"
            tf.write_text(json.dumps({
                "format_version": "1.0",
                "provider_schemas": {
                    "registry.terraform.io/hashicorp/google": {
                        "resource_schemas": {
                            "google_container_cluster": {"block": {"attributes": {"name": {"type": "string", "force_new": True}}}},
                            "google_compute_instance": {"block": {"attributes": {"zone": {"type": "string"}}}},
                            "google_storage_bucket": {"block": {"attributes": {"name": {"type": "string"}}}},
                        }
                    }
                },
            }), encoding="utf-8")
            with mock.patch.object(knowledge, "_walk_tf_block", wraps=knowledge._walk_tf_block) as w_walk:
                res = query_knowledge(kind="tf-schema", input_file=str(tf), query="google_container_cluster")
            self.assertEqual(1, res["count"])
            self.assertEqual(1, w_walk.call_count)

            # tf-schema allows up to 100 MiB (above 20 MiB remote cap) when reading local --input.
            with mock.patch.object(knowledge, "MAX_KNOWLEDGE_BYTES", 10):
                ok_tf = query_knowledge(kind="tf-schema", input_file=str(tf), query="google_container_cluster")
                self.assertEqual(1, ok_tf["count"])
                with self.assertRaises(InvalidQueryError):
                    query_knowledge(kind="bulletin", input_file=str(tf))

    def test_blueprint_scale_diff_and_summarize_diff(self):
        from agentic.capabilities import blueprint

        self.assertEqual(64 * 1024 * 1024, blueprint.MAX_FACTS_FILE_BYTES)
        bp, errs = blueprint.validate_blueprint_data({
            "schema": "kube-agents.blueprint/v1",
            "defaults": {f"f{i}": "ok" for i in range(20)},
            "cohorts": [
                {"name": f"c{c}", "match": {"env": f"env{c}"}, "set": {"f0": f"val{c}"}}
                for c in range(10)
            ],
        })
        self.assertEqual([], errs)
        intent, ierrs = blueprint.validate_intent_data({
            "exceptions": [
                {
                    "id": f"e{e}",
                    "clusters": [f"gke_p_us-central1_cluster-{e:04d}"],
                    "field": f"f{e % 20}",
                    "reason": "approved",
                    "expires_at": "2030-01-01",
                }
                for e in range(200)
            ]
        })
        self.assertEqual([], ierrs)
        facts = []
        for i in range(2000):
            c = i % 10
            row = {
                "name": f"gke_p_us-central1-a_cluster-{i:04d}" if i % 2 == 0 else f"short-{i:04d}",
                "location": "us-central1-a" if i % 2 == 0 else "europe-west1-b",
                "env": f"env{c}",
                "f0": "drift" if i % 25 == 0 else f"val{c}",
            }
            for f in range(1, 20):
                row[f"f{f}"] = "ok"
            facts.append(row)

        now = datetime.datetime(2026, 12, 20, tzinfo=datetime.timezone.utc)
        started = time.monotonic()
        report = blueprint.diff_blueprint(bp, facts, intent=intent, now=now)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0)
        self.assertEqual(2000, report["clusters_evaluated"])

        summary = blueprint.summarize_diff(report, only_drifted=True, limit=5, group_by="region")
        self.assertNotIn("compliant", summary)
        self.assertNotIn("clusters", summary)
        self.assertNotIn("excepted", summary)
        self.assertEqual(5, len(summary["drifted"]))
        self.assertTrue(summary["truncated"])
        self.assertEqual("region", summary["group_by"])
        self.assertEqual(report["summary"]["drifted"], sum(summary["grouped"].values()))
        self.assertIn("us-central1", summary["grouped"])
        self.assertIn("europe-west1", summary["grouped"])


class AdversarialReviewRegressionTest(unittest.TestCase):
    """Regression tests covering P0/P1 security and correctness findings."""

    def test_k8s_raw_path_hardening_and_list_secret_blocking(self):
        called = False

        def runner(argv, timeout):
            nonlocal called
            called = True
            return _ok_json({"kind": "PodList", "items": []})

        for bad_raw in (
            "/api/v1/%2573ecrets",
            "/api/v1/nodes/n1/proxy/metrics",
            "/api/v1/namespaces/kube-system/pods/p1/log",
            "/api/v1/namespaces/default/pods/p1/exec",
            "/api/v1/pods?watch=true",
            "/api/v1/pods?limit=10;watch=true",
            "/api/v1/pods?labelSelector=a&labelSelector=b",
            "/api/v1/secrets;foo=1",
            "/api/v1/pods;foo=1",
            "/api/v1/pods#frag",
            "/api/v1/%2e%2e/secrets",
            "/api/v1/pods%2f..%2fsecrets",
        ):
            with self.subTest(bad_raw=bad_raw):
                with self.assertRaises(PolicyRefusedError):
                    query_k8s(resource=bad_raw, contexts=["ctx-a"], runner=runner)
        self.assertFalse(called)

        # Secret wrapped inside a generic kind: List must be blocked without leaking data.
        def list_secret_runner(argv, timeout):
            return _ok_json(
                {
                    "kind": "List",
                    "items": [
                        {"kind": "ConfigMap", "metadata": {"name": "cm1"}},
                        {"kind": "Secret", "metadata": {"name": "s1"}, "data": {"k": "dmFs"}},
                    ],
                }
            )

        res = query_k8s(resource="configmaps", contexts=["ctx-a"], runner=list_secret_runner, environ={})
        self.assertEqual(0, res["clusters_succeeded"])
        self.assertEqual(1, res["clusters_failed"])
        self.assertEqual([], res["rows"])
        self.assertEqual(0, res["items_matched"])
        self.assertIn("refused by policy", res["errors"][0]["error"].lower())

        # Discovered resource with non-secret plural but kind Secret is blocked before fetch.
        seen_cmds: list[list[str]] = []

        def alias_secret_runner(argv, timeout):
            seen_cmds.append(list(argv))
            if "api-resources" in argv:
                return 0, b"vaultitems   vi   v1   true   Secret\n", b"", 1
            raise AssertionError("must not fetch resource with kind Secret")

        alias_res = query_k8s(resource="vaultitems", contexts=["ctx-a"], runner=alias_secret_runner, environ={})
        self.assertEqual(0, alias_res["clusters_succeeded"])
        self.assertEqual(1, len(seen_cmds))
        self.assertIn("refused by policy", alias_res["errors"][0]["error"].lower())

    def test_k8s_chunked_get_fallback_for_raw_blocked_resources(self):
        # With broker env active, KNOWN_RESOURCES outside KUBECTL_RAW_COLLECTIONS use chunked get.
        seen_broker: list[list[str]] = []

        def broker_runner(argv, timeout):
            seen_broker.append(list(argv))
            return _ok_json({"kind": "ConfigMapList", "items": [{"metadata": {"name": "cm1", "namespace": "default"}}]})

        res = query_k8s(
            resource="configmaps",
            namespace="default",
            contexts=["ctx-a"],
            page_size=100,
            runner=broker_runner,
            environ={"CREDENTIAL_PROXY_URL": "http://127.0.0.1:8080"},
        )
        self.assertEqual(1, res["clusters_succeeded"])
        self.assertEqual(["cm1"], [r["name"] for r in res["rows"]])
        self.assertNotIn("--raw", seen_broker[0])
        self.assertIn("--chunk-size=100", seen_broker[0])
        self.assertIn("-o", seen_broker[0])

        # Without broker env, if a runner returns kubernetes.raw-path refusal, fall back once.
        seen_fallback: list[list[str]] = []

        def fallback_runner(argv, timeout):
            seen_fallback.append(list(argv))
            if "--raw" in argv:
                return 1, b"", b"kubernetes.raw-path: not a collection a raw read may page", 1
            return _ok_json({"kind": "CustomResourceDefinitionList", "items": [{"metadata": {"name": "foos.example.io"}}]})

        fb_res = query_k8s(resource="crds", contexts=["ctx-a"], runner=fallback_runner, environ={})
        self.assertEqual(1, fb_res["clusters_succeeded"])
        self.assertEqual(2, len(seen_fallback))
        self.assertIn("--raw", seen_fallback[0])
        self.assertNotIn("--raw", seen_fallback[1])
        self.assertEqual(["foos.example.io"], [r["name"] for r in fb_res["rows"]])

        # Explicit raw paths never fall back.
        raw_res = query_k8s(
            resource="/api/v1/configmaps",
            contexts=["ctx-a"],
            runner=lambda argv, timeout: (1, b"", b"kubernetes.raw-path: refused", 1),
            environ={},
        )
        self.assertEqual(0, raw_res["clusters_succeeded"])
        self.assertEqual(1, raw_res["clusters_failed"])

    def test_k8s_first_target_deferred_cursor_and_failed_cluster_totals(self):
        # First target deferred with empty cursor yields non-empty inclusive cursor.
        fake_now = [100.0]

        def expired_clock():
            val = fake_now[0]
            fake_now[0] += 10.0
            return val

        res_empty = query_k8s(
            resource="pods",
            contexts=["b", "c"],
            max_workers=1,
            total_timeout_seconds=1.0,
            clock=expired_clock,
            runner=lambda argv, timeout: _ok_json({"kind": "PodList", "items": []}),
            environ={},
        )
        self.assertEqual(2, res_empty["clusters_deferred"])
        self.assertEqual("include:b", res_empty["next_cursor"])
        self.assertTrue(res_empty["resume_required"])
        self.assertTrue(res_empty["next_cursor_inclusive"])
        self.assertEqual("b", res_empty["resume_from_context"])

        # First target deferred after cursor="a" returns include:b (distinct from "a").
        fake_now[0] = 100.0
        res_after = query_k8s(
            resource="pods",
            contexts=["a", "b", "c"],
            cursor="a",
            max_workers=1,
            total_timeout_seconds=1.0,
            clock=expired_clock,
            runner=lambda argv, timeout: _ok_json({"kind": "PodList", "items": []}),
            environ={},
        )
        self.assertEqual("include:b", res_after["next_cursor"])
        self.assertNotEqual("a", res_after["next_cursor"])
        self.assertTrue(res_after["cursor_advanced"])

        # Passing include:b back resumes inclusively at "b", skipping "a".
        targets = [discovery.parse_context_name(c) for c in ("a", "b", "c")]
        page, next_cur = discovery.paginate_targets(targets, cursor="include:b", page_clusters=2)
        self.assertEqual(["b", "c"], [t.context for t in page])
        self.assertEqual("", next_cur)

        # Page-2 failure excludes partial matches from items_matched and aggregates.total.
        calls = [0]

        def p2_fail_runner(argv, timeout):
            calls[0] += 1
            if calls[0] == 1:
                return _ok_json({"kind": "PodList", "metadata": {"continue": "t2"}, "items": [{"metadata": {"name": "p1"}}]})
            return 1, b"", b"HTTP 500 internal error", 1

        fail_res = query_k8s(resource="pods", contexts=["ctx-a"], max_retries=0, runner=p2_fail_runner, environ={})
        self.assertEqual(0, fail_res["clusters_succeeded"])
        self.assertEqual(1, fail_res["clusters_failed"])
        self.assertEqual(0, fail_res["items_scanned"])
        self.assertEqual(0, fail_res["items_matched"])
        self.assertEqual(0, fail_res["aggregates"]["total"])
        self.assertEqual({}, fail_res["aggregates"]["by_cluster"])
        self.assertEqual(1, fail_res["partial_items_matched"])

    def test_gcp_aggregated_pagination_restore_plans_page2_403_and_adc_sanitization(self):
        # 1. aggregated/commitments dict items merge across pages.
        class AggSession:
            def get(self, url, timeout):
                if "pageToken=p2" in url:
                    body = {
                        "items": {
                            "regions/us-central1": {"commitments": [{"name": "c2"}]},
                            "regions/europe-west1": {"commitments": [{"name": "c3"}]},
                        }
                    }
                else:
                    body = {
                        "items": {"regions/us-central1": {"commitments": [{"name": "c1"}]}},
                        "nextPageToken": "p2",
                    }
                return SimpleNamespace(status_code=200, content=json.dumps(body).encode("utf-8"))

        agg = query_gcp(
            path="compute.googleapis.com/compute/v1/projects/proj-a/aggregated/commitments",
            paginate=True,
            auth_mode="broker",
            environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
            broker_session_factory=AggSession,
        )
        self.assertEqual(2, agg["pages_fetched"])
        self.assertEqual(["c1", "c2"], [c["name"] for c in agg["data"]["items"]["regions/us-central1"]["commitments"]])
        self.assertEqual(["c3"], [c["name"] for c in agg["data"]["items"]["regions/europe-west1"]["commitments"]])

        # 2. restorePlans preferred even when unreachable appears first.
        class RestorePlanSession:
            def get(self, url, timeout):
                if "pageToken=p2" in url:
                    body = {"unreachable": ["locations/b"], "restorePlans": [{"name": "rp2"}]}
                else:
                    body = {"unreachable": ["locations/a"], "restorePlans": [{"name": "rp1"}], "nextPageToken": "p2"}
                return SimpleNamespace(status_code=200, content=json.dumps(body).encode("utf-8"))

        rp = query_gcp(
            path="gkebackup.googleapis.com/v1/projects/proj-a/locations/-/restorePlans",
            paginate=True,
            auth_mode="broker",
            environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
            broker_session_factory=RestorePlanSession,
        )
        self.assertEqual(["rp1", "rp2"], [r["name"] for r in rp["data"]["restorePlans"]])

        # 3. Page-2 403 SECURITY_POLICY_BLOCKED raises PolicyRefusedError.
        class Page2BlockSession:
            def get(self, url, timeout):
                if "pageToken=p2" in url:
                    return SimpleNamespace(
                        status_code=403,
                        content=json.dumps({"code": "SECURITY_POLICY_BLOCKED", "message": "blocked"}).encode("utf-8"),
                    )
                return SimpleNamespace(status_code=200, content=b'{"services":[{"id":"1"}],"nextPageToken":"p2"}')

        with self.assertRaises(PolicyRefusedError):
            query_gcp(
                path="cloudbilling.googleapis.com/v1/services",
                paginate=True,
                auth_mode="broker",
                environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
                broker_session_factory=Page2BlockSession,
            )

        # 4. Multi-project mode does not swallow PolicyRefusedError (route or broker 403).
        with self.assertRaises(PolicyRefusedError):
            query_gcp(
                path="storage.googleapis.com/storage/v1/b?project={project}",
                projects=["proj-a"],
                auth_mode="broker",
                environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
            )

        with self.assertRaises(PolicyRefusedError):
            query_gcp(
                path="logging.googleapis.com/v2/projects/{project}/sinks",
                projects=["proj-a"],
                auth_mode="broker",
                environ={gcp.BROKER_URL_ENV: "http://127.0.0.1:8080"},
                broker_session_factory=lambda: SimpleNamespace(
                    get=lambda url, timeout: SimpleNamespace(
                        status_code=403,
                        content=b'{"code":"SECURITY_POLICY_BLOCKED","message":"nope"}',
                    )
                ),
            )

        # 5. ADC mode strips credential query keys and enforces upstream_fields strictly.
        gcp.clear_adc_token_cache()
        seen_urls: list[str] = []

        class InspectSession:
            def get(self, url, *, headers, timeout, allow_redirects, stream=True):
                seen_urls.append(url)
                return SimpleNamespace(status_code=200, content=b'{"clusters":[]}')

        query_gcp(
            path="container.googleapis.com/v1/projects/proj-a/locations/-/clusters?filter=my_fields=1&fields=masterAuth&$fields=*&key=secret1&%61ccess_token=tok2;oauth_token=tok3",
            auth_mode="adc",
            runner=lambda argv, timeout: (0, b"adc-tok", b"", 1),
            adc_session_factory=InspectSession,
        )
        sent = seen_urls[0]
        self.assertNotIn("secret1", sent)
        self.assertNotIn("tok2", sent)
        self.assertNotIn("tok3", sent)
        self.assertNotIn("masterAuth", sent)
        self.assertNotIn("$fields", sent)
        self.assertIn("filter=my_fields=1", sent)
        self.assertIn("fields=clusters(", sent)

    def test_pricing_cache_fallback_no_poisoning_and_autopilot_zero_note(self):
        import cloud_billing_pricing as cbp
        import credential_proxy_client

        # Broker unreachable with cache_dir and require_live=False falls back and does not poison offline=False cache.
        class FailingSession:
            pass

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(cbp, "_broker_relay_configured", return_value=True), \
                 mock.patch.object(credential_proxy_client, "ApiSession", return_value=FailingSession()), \
                 mock.patch.object(cbp, "resolve_catalog_service_ids", side_effect=ConnectionError("broker down")):
                res = estimate_price(
                    cpu_cores=1.0,
                    memory_gib=4.0,
                    region="us-central1",
                    offline=False,
                    require_live=False,
                    cache_dir=tmp,
                )
            self.assertEqual(cbp.PRICING_SOURCE_CATALOG_REFERENCE, res["source"])
            # Ensure reference catalog was NOT cached under offline=False.
            cache = FileTTLCache(tmp)
            hit, _ = cache.get(pricing._region_rates_cache_key(cache, "us-central1", False))
            self.assertFalse(hit)

            # With require_live=True, failure raises InvalidQueryError.
            with mock.patch.object(cbp, "_broker_relay_configured", return_value=True), \
                 mock.patch.object(credential_proxy_client, "ApiSession", return_value=FailingSession()), \
                 mock.patch.object(cbp, "resolve_catalog_service_ids", side_effect=ConnectionError("broker down")):
                with self.assertRaises(InvalidQueryError):
                    estimate_price(
                        cpu_cores=1.0,
                        memory_gib=4.0,
                        region="us-central1",
                        offline=False,
                        require_live=True,
                        cache_dir=tmp,
                    )

        # Autopilot with memory_gib=0 attaches explicit delta warning note without altering ratio math.
        ap_zero = estimate_price(cpu_cores=0.55, memory_gib=0.0, mode="autopilot", offline=True)
        pad_info = ap_zero["breakdown"]["autopilot_ratio_padding"]
        self.assertTrue(pad_info["padded"])
        self.assertEqual(0.55, pad_info["billed_memory_gib"])
        self.assertIn("delta", pad_info.get("note", "").lower())

    def test_analyzer_recursion_error_and_non_finite_timeout(self):
        deep_code = "1+" * 30000 + "1"
        res = run_analysis(code=deep_code, data={})
        self.assertEqual("error", res["status"])
        self.assertIn("RecursionError", res["error"])

        for bad_to in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(timeout=bad_to):
                with self.assertRaises(InvalidQueryError):
                    run_analysis(code="1+1", data={}, timeout_seconds=bad_to)

        exc_res = run_analysis(code="try:\n    pass\nexcept Exception as __builtins__:\n    pass\n", data={})
        self.assertEqual("refused", exc_res["status"])

    def test_discovery_resolved_scope_v1_clusters_ref_and_scope_required(self):
        import fleet_scope_targets

        # Standalone fallback (fleet_scope_targets absent) handles v1 resolved-scope.json with clustersRef + digest.
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            listing_bytes = gzip.compress(
                json.dumps({
                    "member-a": {"at": "2026-12-22T00:00:00Z", "clusters": [["us-central1", "c1"]]},
                    "excl-proj": {"at": "2026-12-22T00:00:00Z", "clusters": [["us-central1", "bad"]]},
                }).encode("utf-8")
            )
            listing_path = tp / "scope-clusters.json.gz"
            listing_path.write_bytes(listing_bytes)
            digest = hashlib.sha256(listing_bytes).hexdigest()

            scope_doc = {
                "v": 1,
                "resolvedAt": "2026-12-22T00:00:00Z",
                "state": "ok",
                "memberHash": "abc123",
                "excludedProjects": ["excl-proj"],
                "projects": [
                    {"id": "member-a", "via": ["folders/1"], "outcome": "ok", "confirmedAt": "2026-12-22T00:00:00Z"},
                    {"id": "excl-proj", "via": ["folders/1"], "outcome": "ok", "confirmedAt": "2026-12-22T00:00:00Z"},
                ],
                "clustersRef": {"resolvedAt": "2026-12-22T00:00:00Z", "sha256": digest},
            }
            scope_path = tp / "resolved-scope.json"
            scope_path.write_text(json.dumps(scope_doc), encoding="utf-8")

            with mock.patch("importlib.import_module", side_effect=ImportError("no fleet_scope_targets")):
                targets = discovery.discover_scope_targets(scope_file=str(scope_path), clusters_file=str(listing_path))
            self.assertEqual(["gke_member-a_us-central1_c1"], [t.context for t in targets])

            # Digest mismatch yields empty list (never loads unverified clusters_file).
            bad_doc = {**scope_doc, "clustersRef": {"resolvedAt": "2026-12-22T00:00:00Z", "sha256": "0" * 64}}
            scope_path.write_text(json.dumps(bad_doc), encoding="utf-8")
            err_buf = io.StringIO()
            with mock.patch("importlib.import_module", side_effect=ImportError("no fleet_scope_targets")), \
                 redirect_stderr(err_buf):
                bad_targets = discovery.discover_scope_targets(scope_file=str(scope_path), clusters_file=str(listing_path))
            self.assertEqual([], bad_targets)
            self.assertIn("digest mismatch", err_buf.getvalue())

            # projects: [] with excludedProjects must NOT treat excludedProjects as targets.
            empty_doc = {
                "v": 1,
                "resolvedAt": "2026-12-22T00:00:00Z",
                "state": "ok",
                "excludedProjects": ["excl-proj"],
                "projects": [],
            }
            scope_path.write_text(json.dumps(empty_doc), encoding="utf-8")
            with mock.patch("importlib.import_module", side_effect=ImportError("no fleet_scope_targets")):
                self.assertEqual([], discovery.discover_scope_targets(scope_file=str(scope_path)))
                self.assertEqual([], discovery.load_clusters_file(str(scope_path)))

        # ScopeRequired fails closed with PolicyRefusedError (exit code 3 in CLI).
        with mock.patch.object(fleet_scope_targets, "list_scope_clusters", side_effect=fleet_scope_targets.ScopeRequired("scope required")):
            with self.assertRaises(PolicyRefusedError):
                discovery.discover_scope_targets(scope_file="/tmp/fake-scope.json")
            code, out, _ = _run_cli(["k8s", "--resource", "nodes", "--scope-file", "/tmp/fake-scope.json"])
            self.assertEqual(EXIT_POLICY_REFUSED, code)
            self.assertEqual("refused", json.loads(out)["status"])

    def test_knowledge_no_xml_import_and_safe_feed_parsing(self):
        source = Path(knowledge.__file__).resolve().read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual("xml", alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotEqual("xml", node.module.split(".", 1)[0])

        # Namespaced Atom with CDATA parses cleanly.
        atom_cdata = (
            '<?xml version="1.0"?>'
            '<atom:feed xmlns:atom="http://www.w3.org/2005/Atom">'
            "<atom:entry><atom:id>gcp-99</atom:id><atom:title>GCP-2026-099 Critical</atom:title>"
            '<atom:link href="https://docs.cloud.google.com/b/99"/>'
            "<atom:published>2026-12-20T00:00:00Z</atom:published>"
            "<atom:content><![CDATA[<p>Fixes CVE-2026-77777 in 1.32.1-gke.100</p>]]></atom:content>"
            "</atom:entry></atom:feed>"
        ).encode("utf-8")
        parsed = knowledge.parse_bulletins(atom_cdata)
        self.assertEqual(1, len(parsed))
        self.assertEqual("gcp-99", parsed[0]["id"])
        self.assertEqual("https://docs.cloud.google.com/b/99", parsed[0]["link"])
        self.assertEqual(["CVE-2026-77777"], parsed[0]["cves"])
        self.assertEqual(["1.32.1-gke.100"], parsed[0]["versions"])

        # DOCTYPE / ENTITY payloads do not expand entities.
        xxe = b'<!DOCTYPE feed [<!ENTITY xxe "LEAKED">]><feed><entry><title>&xxe;</title></entry></feed>'
        self.assertNotIn("LEAKED", json.dumps(knowledge.parse_bulletins(xxe)))


if __name__ == "__main__":
    unittest.main()
