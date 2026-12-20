"""Offline unit tests for `agentic.fleet_query` (all external commands and HTTP stubbed)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import api_policy
from agentic.fleet_query import (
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
            # No stray temp files left behind.
            self.assertEqual([f"{key}.json"], os.listdir(tmp))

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

        gc_inc, gc_exc, gc_rec = discovery.discover_gcloud_clusters(
            project="demo-proj", exclude=["c2"], runner=runner
        )
        self.assertEqual(["gke_demo-proj_us-central1_c1"], [t.context for t in gc_inc])
        self.assertEqual(["demo-proj/us-east1-b/c2"], gc_exc)
        self.assertEqual(0, gc_rec.exit_code)


class K8sQueryTest(unittest.TestCase):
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
            self.assertEqual({"clusters": [{"name": "c1", "location": "us-central1", "status": "RUNNING", "id": "1"}]}, res["data"])
            serialized = json.dumps(res)
            self.assertNotIn(sentinel_tok, serialized)
            for fname in os.listdir(tmp):
                self.assertNotIn(sentinel_tok, (Path(tmp) / fname).read_text(encoding="utf-8"))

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
        import threading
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


if __name__ == "__main__":
    unittest.main()
