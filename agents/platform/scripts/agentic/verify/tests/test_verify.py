"""Offline unit and local-binary tests for `agentic.verify` (Primitive P4)."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[3]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agentic.verify import autonomy, cli, contract, invariants, killswitch, render  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    return _git(root, "rev-parse", "HEAD")


def _commit_files(root: Path, files: dict[str, str], msg: str = "update") -> str:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", msg)
    return _git(root, "rev-parse", "HEAD")


class ContractAndVerdictTest(unittest.TestCase):
    def test_unknown_never_counts_as_pass(self) -> None:
        self.assertEqual(contract.compute_verdict([]), contract.VERDICT_UNKNOWN)
        self.assertEqual(contract.compute_verdict([], allow_empty=True), contract.VERDICT_PASS)
        p = contract.AssertionResult("a", contract.VERDICT_PASS, "ok")
        u = contract.AssertionResult("b", contract.VERDICT_UNKNOWN, "missing")
        f = contract.AssertionResult("c", contract.VERDICT_FAIL, "bad")
        self.assertEqual(contract.compute_verdict([p]), contract.VERDICT_PASS)
        self.assertEqual(contract.compute_verdict([p, u]), contract.VERDICT_UNKNOWN)
        self.assertEqual(contract.compute_verdict([p, u, f]), contract.VERDICT_FAIL)
        self.assertEqual(contract.compute_verdict([p], rendered_unknown=True), contract.VERDICT_UNKNOWN)
        self.assertEqual(contract.exit_code_for_verdict(contract.VERDICT_PASS), 0)
        self.assertEqual(contract.exit_code_for_verdict(contract.VERDICT_FAIL), 1)
        self.assertEqual(contract.exit_code_for_verdict(contract.VERDICT_UNKNOWN), 3)

    def test_loads_capability_yaml_and_validates_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cap = Path(tmp) / "capability.yaml"
            cap.write_text(
                "schema: kube-agents.capability/v1\n"
                "name: sample-pack\n"
                "verification:\n"
                "  mode: automerge-eligible\n"
                "  require_receipts: true\n"
                "  invariants:\n"
                "    - type: no_privileged\n",
                encoding="utf-8",
            )
            loaded = contract.load_contract(cap)
            self.assertEqual(loaded["mode"], contract.MODE_PRE_PR)
            self.assertTrue(loaded["require_receipts"])
            self.assertTrue(loaded["automerge_opt_in"])
        res = contract.VerifyResult(
            mode=contract.MODE_PRE_PR,
            verdict=contract.VERDICT_PASS,
            risk=contract.RiskSummary(level="low", supported=True, disruption="in-place"),
            rendered_formats=("yaml",),
            assertions=(contract.AssertionResult("ok", "pass", "good"),),
            automerge_eligible=True,
        )
        self.assertEqual(contract.validate_result(res.to_dict()), [])

    def test_init_and_declarative_recipe_are_stdlib_only(self) -> None:
        code = (
            "import sys; sys.modules['yaml'] = None; sys.modules['requests'] = None; "
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r}); "
            "from agentic.verify import declarative_recipe; "
            "assert declarative_recipe.parse_cpu_millicores('250m') == 250.0; "
            "assert declarative_recipe.parse_memory_bytes('1Gi') == 1024**3"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class RenderTest(unittest.TestCase):
    def test_terraform_hcl_plan_schema_and_kcc(self) -> None:
        base_tf = (
            'resource "google_container_cluster" "primary" {\n'
            '  name        = "dev"\n'
            '  location    = "us-central1"\n'
            '  network     = "default"\n'
            '  description = "old"\n'
            '  resource_labels = { env = "dev" }\n'
            '  node_config {\n'
            '    machine_type = "e2-standard-4"\n'
            '    workload_metadata_config { mode = "GCE_METADATA" }\n'
            '  }\n'
            '}\n'
        )
        _, d_in_place, sup_ip = render.classify_terraform_diff(base_tf, base_tf.replace('"old"', '"new"'))
        self.assertEqual((d_in_place, sup_ip), ("in-place", True))

        _, d_recreate, sup_nr = render.classify_terraform_diff(base_tf, base_tf.replace("e2-standard-4", "n2-standard-4"))
        self.assertEqual((d_recreate, sup_nr), ("node-recreate", True))

        _, d_meta, sup_m = render.classify_terraform_diff(base_tf, base_tf.replace("GCE_METADATA", "GKE_METADATA"))
        self.assertEqual((d_meta, sup_m), ("node-recreate", True))

        _, d_new, sup_fn = render.classify_terraform_diff(base_tf, base_tf.replace("us-central1", "us-east1"))
        self.assertEqual((d_new, sup_fn), ("forces-new", True))

        schema = {
            "provider_schemas": {
                "registry.terraform.io/hashicorp/google": {
                    "resource_schemas": {
                        "google_container_cluster": {
                            "block": {"attributes": {"description": {"force_new": True}}}
                        }
                    }
                }
            }
        }
        _, d_override, _ = render.classify_terraform_diff(
            base_tf, base_tf.replace('"old"', '"new"'), provider_schema=schema
        )
        self.assertEqual(d_override, "forces-new")

        plan = {
            "resource_changes": [
                {
                    "address": "google_container_node_pool.pool",
                    "type": "google_container_node_pool",
                    "change": {"actions": ["delete", "create"], "replace_paths": [["node_config", 0, "machine_type"]]},
                }
            ]
        }
        _, p_level, p_sup = render.classify_terraform_plan(plan)
        self.assertEqual((p_level, p_sup), ("node-recreate", True))

        kcc_before = {
            "apiVersion": "container.cnrm.cloud.google.com/v1beta1",
            "kind": "ContainerNodePool",
            "metadata": {"name": "pool-a"},
            "spec": {"nodeConfig": {"machineType": "e2-standard-4"}},
        }
        kcc_after = {
            "apiVersion": "container.cnrm.cloud.google.com/v1beta1",
            "kind": "ContainerNodePool",
            "metadata": {"name": "pool-a"},
            "spec": {"nodeConfig": {"machineType": "n2-standard-8"}},
        }
        _, k_level, k_sup = render.classify_kcc_diff(kcc_before, kcc_after)
        self.assertEqual((k_level, k_sup), ("node-recreate", True))

    def test_missing_helm_binary_returns_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(repo, {"chart/Chart.yaml": "apiVersion: v2\nname: app\nversion: 0.1.0\n", "chart/values.yaml": "replicas: 1\n"})
            head = _commit_files(repo, {"chart/values.yaml": "replicas: 2\n"})
            with mock.patch("agentic.verify.render.shutil.which", return_value=None):
                out = render.render_changes(repo_dir=repo, base_ref=base, head_ref=head)
            self.assertTrue(out["has_unknown"])
            self.assertEqual(out["disruption"], "unknown")
            self.assertIn("helm", out["rendered_formats"])

    @unittest.skipUnless(shutil.which("helm"), "helm binary not installed")
    def test_real_helm_template_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(
                repo,
                {
                    "chart/Chart.yaml": "apiVersion: v2\nname: demo\nversion: 0.1.0\n",
                    "chart/values.yaml": "replicas: 2\n",
                    "chart/templates/deploy.yaml": (
                        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: demo\n  namespace: dev\n"
                        "spec:\n  replicas: {{ .Values.replicas }}\n"
                    ),
                },
            )
            head = _commit_files(repo, {"chart/values.yaml": "replicas: 3\n"})
            out = render.render_changes(repo_dir=repo, base_ref=base, head_ref=head)
            self.assertFalse(out["has_unknown"], out["errors"])
            self.assertIn("helm", out["rendered_formats"])
            self.assertEqual(out["objects_after"][0]["spec"]["replicas"], 3)

    @unittest.skipUnless(shutil.which("kubectl") or shutil.which("kustomize"), "kubectl/kustomize not installed")
    def test_real_kustomize_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(
                repo,
                {
                    "app/kustomization.yaml": "resources:\n  - cm.yaml\n",
                    "app/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\n  namespace: dev\ndata:\n  k: v1\n",
                },
            )
            head = _commit_files(
                repo,
                {"app/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\n  namespace: dev\ndata:\n  k: v2\n"},
            )
            out = render.render_changes(repo_dir=repo, base_ref=base, head_ref=head)
            self.assertFalse(out["has_unknown"], out["errors"])
            self.assertIn("kustomize", out["rendered_formats"])
            self.assertEqual(out["objects_after"][0]["data"]["k"], "v2")


class InvariantsTest(unittest.TestCase):
    def test_core_invariants(self) -> None:
        rendered: dict[str, Any] = {
            "changed_files": ["clusters/dev/app.yaml"],
            "diff_stats": {"files": 1, "added_lines": 2, "removed_lines": 1, "total_lines": 3},
            "diff": "",
            "rendered_files": [],
            "objects_after": [
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": {"name": "api", "namespace": "dev"},
                    "spec": {
                        "replicas": 3,
                        "template": {
                            "metadata": {"labels": {"app": "api"}},
                            "spec": {
                                "containers": [
                                    {
                                        "name": "api",
                                        "resources": {"requests": {"cpu": "500m", "memory": "1Gi"}},
                                    }
                                ]
                            },
                        },
                    },
                },
                {
                    "apiVersion": "policy/v1",
                    "kind": "PodDisruptionBudget",
                    "metadata": {"name": "api-pdb", "namespace": "dev"},
                    "spec": {"minAvailable": 2, "selector": {"matchLabels": {"app": "api"}}},
                },
            ],
        }
        receipts = [{"command": "kubectl get pods -n dev", "exit_code": 0}]
        ctx = {"p95_working_set": "512Mi", "cluster_mode": "autopilot"}
        specs = [
            {"type": "command_receipts_present", "require_zero_exit": True},
            {"type": "diff_max_files", "max": 2},
            {"type": "diff_max_lines", "max": 10},
            {"type": "path_allowlist", "patterns": ["clusters/dev/*"]},
            {"type": "path_denylist", "patterns": [".github/*"]},
            {"type": "yaml_field_expr", "kind": "Deployment", "path": "spec.replicas", "op": ">=", "value": 2},
            {"type": "yaml_field_expr", "kind": "Deployment", "path": "metadata.name", "op": "matches", "value": "^api$"},
            {"type": "all_objects_match", "expr": {"path": "metadata.namespace", "op": "in", "value": ["dev", "staging"]}},
            {"type": "no_objects_match", "expr": {"path": "kind", "op": "==", "value": "ClusterRoleBinding"}},
            {"type": "no_privileged"},
            {"type": "no_sec" + "ret_values"},
            {"type": "system_namespaces_excluded"},
            {"type": "memory_headroom", "multiplier": 1.25},
            {"type": "pdb_allows_disruption"},
            {"type": "autopilot_ratio"},
        ]
        results = invariants.evaluate_all(specs, rendered, receipts=receipts, context=ctx)
        self.assertTrue(all(r.status == "pass" for r in results), [(r.name, r.status, r.detail) for r in results])

    def test_memory_headroom_missing_is_unknown(self) -> None:
        rendered = {
            "objects_after": [
                {
                    "kind": "Deployment",
                    "metadata": {"name": "api", "namespace": "dev"},
                    "spec": {"template": {"spec": {"containers": [{"name": "api", "resources": {"requests": {"memory": "512Mi"}}}]}}},
                }
            ]
        }
        res = invariants.evaluate_invariant({"type": "memory_headroom"}, rendered, context={})
        self.assertEqual(res.status, "unknown")

    def test_webhook_and_privileged_and_autopilot_failures(self) -> None:
        rendered = {
            "objects_after": [
                {
                    "kind": "ValidatingWebhookConfiguration",
                    "metadata": {"name": "deny-all"},
                    "webhooks": [{"name": "v.example.com", "failurePolicy": "Fail"}],
                },
                {
                    "kind": "Pod",
                    "metadata": {"name": "bad", "namespace": "dev"},
                    "spec": {
                        "containers": [
                            {
                                "name": "c",
                                "securityContext": {"privileged": True},
                                "resources": {"requests": {"cpu": "100m", "memory": "4Gi"}},
                            }
                        ]
                    },
                },
            ]
        }
        self.assertEqual(invariants.evaluate_invariant("system_namespaces_excluded", rendered).status, "fail")
        self.assertEqual(invariants.evaluate_invariant("no_privileged", rendered).status, "fail")
        self.assertEqual(invariants.evaluate_invariant("autopilot_ratio", rendered).status, "fail")


class AutonomyAndKillSwitchTest(unittest.TestCase):
    def test_autonomy_pause_resume_and_dial_state_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "dial.json"
            autonomy.set_level(level="automerge", actor="U123456", reason="enable", state_file=state_file)
            paused = autonomy.pause(actor="oncall@example.com", reason="incident", state_file=state_file)
            self.assertTrue(paused["paused"])
            self.assertEqual(paused["effective_level"], "explain")
            self.assertEqual(paused["previous_level"], "automerge")
            resumed = autonomy.resume(actor="svc:ops-bot", reason="all clear", state_file=state_file)
            self.assertFalse(resumed["paused"])
            self.assertEqual(resumed["effective_level"], "automerge")
            self.assertEqual(len(resumed["audit_log"]), 3)

            import dial_state

            with mock.patch.object(dial_state, "state_path", return_value=state_file):
                ds = dial_state.read_state()
            self.assertEqual(ds["level"], "automerge")

    def test_killswitch_all_five_forges_and_gitlab_nonblocking(self) -> None:
        sha = "a" * 40
        for forge_name in killswitch.SUPPORTED_FORGES:
            adapter = killswitch.build_forge_adapter(forge_name)
            posted: list[tuple[str, str, Any]] = []

            class _FakeAdapter:
                name = adapter.name
                labels = adapter.labels
                commit_statuses = adapter.commit_statuses
                text_sets_labels = type(adapter).text_sets_labels

                def proposal_list(self, _api: Any, _repo: str, _payload: dict[str, Any]) -> dict[str, Any]:
                    return {
                        "proposals": [
                            {"number": 7, "labels": ["kube-agents:auto-merge"], "sourceRevision": sha}
                        ]
                    }

                def proposal_update(self, _api: Any, _repo: str, payload: dict[str, Any]) -> dict[str, Any]:
                    posted.append(("update", str(payload["number"]), payload))
                    return {"proposal": {"number": 7, "labels": []}}

                def commit_status_get(self, _api: Any, _repo: str, _payload: dict[str, Any]) -> dict[str, Any]:
                    return {"status": {"state": "success"}}

                def commit_status_set(self, _api: Any, _repo: str, payload: dict[str, Any]) -> dict[str, Any]:
                    posted.append(("status", payload["revision"], payload))
                    return {"status": payload}

            with tempfile.TemporaryDirectory() as tmp:
                sf = Path(tmp) / "dial.json"
                dry = killswitch.run_killswitch(
                    repo="acme/infra",
                    forge_name=forge_name,
                    actor="ops@example.com",
                    reason="drill",
                    execute=False,
                    state_file=sf,
                    forge_adapter=_FakeAdapter(),
                    api=lambda *a, **k: {},
                )
                self.assertTrue(dry["dry_run"])
                self.assertEqual(posted, [])
                self.assertFalse(autonomy.get_status(state_file=sf)["paused"])

                live = killswitch.run_killswitch(
                    repo="acme/infra",
                    forge_name=forge_name,
                    actor="ops@example.com",
                    reason="drill",
                    execute=True,
                    state_file=sf,
                    forge_adapter=_FakeAdapter(),
                    api=lambda *a, **k: {},
                )
                self.assertTrue(live["executed"])
                self.assertTrue(autonomy.get_status(state_file=sf)["paused"])
                expected_state = "canceled" if forge_name == "gitlab" else "pending"
                self.assertEqual(live["statuses_reset"][0]["state"], expected_state)
                if forge_name in ("github", "gitea"):
                    self.assertEqual(len(live["labels_removed"]), 1)
                else:
                    self.assertEqual(live["labels_removed"], [])

    def test_risk_classifier_terraform_and_multi_forge_parity(self) -> None:
        from risk_classifier.classifier import classify_changes
        from risk_classifier.types import CHANGE_MODIFIED, FileChange

        before = b'resource "google_container_cluster" "c" {\n  location = "us-central1"\n  description = "a"\n}\n'
        after_ip = b'resource "google_container_cluster" "c" {\n  location = "us-central1"\n  description = "b"\n}\n'
        after_fn = b'resource "google_container_cluster" "c" {\n  location = "us-east1"\n  description = "a"\n}\n'
        r_ip = classify_changes([FileChange("infra/dev/main.tf", CHANGE_MODIFIED, before=before, after=after_ip)])
        self.assertTrue(r_ip.supported)
        self.assertEqual(r_ip.risk_level, "low")
        r_fn = classify_changes([FileChange("infra/dev/main.tf", CHANGE_MODIFIED, before=before, after=after_fn)])
        self.assertTrue(r_fn.supported)
        self.assertEqual(r_fn.risk_level, "critical")

        import post_merge_stepdown
        import reconciler_sync

        self.assertEqual(
            post_merge_stepdown.is_automerge_marked(
                {"url": "https://gitlab.com/acme/infra/-/merge_requests/3", "labels": ["kube-agents:auto-merge"]}
            ),
            (False, ""),
        )
        self.assertEqual(
            post_merge_stepdown.is_automerge_marked(
                {
                    "url": "https://gitlab.com/acme/infra/-/merge_requests/3",
                    "commitStatuses": {"kube-agents/auto-merge": "success"},
                }
            ),
            (True, "status"),
        )
        self.assertEqual(
            post_merge_stepdown.is_automerge_marked(
                {
                    "url": "https://bitbucket.org/acme/infra/pull-requests/4",
                    "statuses": [{"key": "kube-agents/auto-merge", "state": "SUCCESSFUL"}],
                }
            ),
            (True, "status"),
        )
        sha = "b" * 40
        oci_ks = {
            "apiVersion": "kustomize.toolkit.fluxcd.io/v1",
            "kind": "Kustomization",
            "spec": {"sourceRef": {"kind": "OCIRepository", "name": "apps"}},
            "status": {"lastAppliedRevision": "latest@sha256:" + "1" * 64},
        }
        oci_src = {
            "apiVersion": "source.toolkit.fluxcd.io/v1beta2",
            "kind": "OCIRepository",
            "status": {
                "artifact": {
                    "revision": "latest@sha256:" + "1" * 64,
                    "metadata": {"org.opencontainers.image.revision": sha},
                }
            },
        }
        self.assertEqual(reconciler_sync.read_sync(oci_ks, sha, source=oci_src).state, reconciler_sync.APPLIED)

        remote_argo = {
            "apiVersion": "argoproj.io/v1alpha1",
            "kind": "Application",
            "spec": {
                "source": {"repoURL": "https://github.com/acme/infra.git"},
                "destination": {"name": "spoke-a", "namespace": "shop"},
            },
            "status": {"sync": {"status": "Synced", "revision": sha}},
        }
        self.assertEqual(reconciler_sync.read_remote_argo_sync(remote_argo, sha, "p/us-central1/spoke-a").state, reconciler_sync.APPLIED)
        self.assertEqual(reconciler_sync.read_remote_argo_sync(remote_argo, sha, "p/us-central1/other").state, reconciler_sync.UNKNOWN)

    def test_cli_check_and_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_repo(
                repo,
                {"clusters/dev/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\n  namespace: dev\ndata:\n  a: '1'\n"},
            )
            head = _commit_files(
                repo,
                {"clusters/dev/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\n  namespace: dev\ndata:\n  a: '2'\n"},
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["preflight", "--repo", str(repo), "--base", base, "--head", head])
            self.assertEqual(rc, 0, buf.getvalue())
            self.assertIn("Verification Preflight: PASS", buf.getvalue())

            contract_file = root / "verify.yaml"
            contract_file.write_text("invariants:\n  - type: diff_max_files\n    max: 1\n", encoding="utf-8")
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(["check", "--contract", str(contract_file), "--repo", str(repo), "--base", base, "--head", head])
            self.assertEqual(rc2, 0, buf2.getvalue())
            payload = json.loads(buf2.getvalue())
            self.assertEqual(payload["schema"], "kube-agents.verify/v1")
            self.assertEqual(payload["verdict"], "pass")


class LoopbackGitLabForgeTest(unittest.TestCase):
    def test_real_gitlab_adapter_posts_canceled_not_pending(self) -> None:
        sha = "c" * 40
        recorded: list[tuple[str, str, Any]] = []

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

            def _send(self, code: int, data: Any) -> None:
                raw = json.dumps(data).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                recorded.append(("GET", self.path, None))
                if "/merge_requests" in self.path:
                    self._send(200, [{"iid": 5, "title": "t", "state": "opened", "sha": sha, "source_branch": "b", "target_branch": "main", "labels": ["kube-agents:auto-merge"], "author": {"username": "bot"}, "web_url": "http://127.0.0.1/acme/infra/-/merge_requests/5"}])
                    return
                if "/repository/commits/" in self.path and "/statuses" in self.path:
                    self._send(200, [{"id": 10, "name": "kube-agents/auto-merge", "status": "success", "description": "ok"}])
                    return
                self._send(404, {})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else None
                recorded.append(("POST", self.path, body))
                self._send(201, {"status": "canceled"})

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            with tempfile.TemporaryDirectory() as tmp:
                sf = Path(tmp) / "dial.json"
                out = killswitch.run_killswitch(
                    repo="acme/infra",
                    forge_name="gitlab",
                    actor="oncall@example.com",
                    reason="stop",
                    execute=True,
                    state_file=sf,
                    api_base=f"http://127.0.0.1:{port}/api/v4",
                )
            self.assertEqual(out["errors"], [])
            posts = [body for method, _path, body in recorded if method == "POST"]
            self.assertEqual(len(posts), 1)
            self.assertEqual(posts[0]["state"], "canceled")
            self.assertNotEqual(posts[0]["state"], "pending")
            self.assertEqual(out["labels_removed"], [])
        finally:
            server.shutdown()
            server.server_close()


class KillswitchImportIsolationTests(unittest.TestCase):
    def test_import_forge_modules_ignores_shadowed_providers(self) -> None:
        import types
        from agentic.verify import killswitch

        fake = types.ModuleType("providers")
        prev = {k: v for k, v in sys.modules.items() if k == "providers" or k.startswith("providers.")}
        for k in list(prev):
            sys.modules.pop(k, None)
        sys.modules["providers"] = fake
        try:
            prov, broker = killswitch._import_forge_modules()
            self.assertTrue(hasattr(prov, "AVAILABLE"))
            self.assertTrue(hasattr(broker, "clear_automerge_marks_for_forge"))
            self.assertIs(sys.modules.get("providers"), fake)
        finally:
            for k in list(sys.modules):
                if k == "providers" or k.startswith("providers."):
                    sys.modules.pop(k, None)
            sys.modules.update(prev)


    def test_render_does_not_skip_tf_alongside_kustomize_or_helm(self) -> None:
        from agentic.verify import render as vrender

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
            (repo / "kustomization.yaml").write_text("apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources: []\n")
            (repo / "main.tf").write_text('resource "google_container_node_pool" "p" {\n  node_config { oauth_scopes = ["a"] }\n}\n')
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            (repo / "main.tf").write_text('resource "google_container_node_pool" "p" {\n  node_config { oauth_scopes = ["b"] }\n}\n')
            out = vrender.render_changes(repo_dir=str(repo), base_ref="HEAD")
            self.assertIn("terraform", out["rendered_formats"])
            self.assertNotIn("kustomize", out["rendered_formats"])
            self.assertEqual(out["disruption"], "node-recreate")


class ScalePhase5AndUxTests(unittest.TestCase):
    def test_plain_yaml_and_tf_skip_archive_and_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(
                repo,
                {
                    "clusters/dev/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\n  namespace: dev\ndata:\n  a: '1'\n",
                    "infra/a.tf": 'resource "google_container_cluster" "c" {\n  description = "old"\n}\n',
                    "infra/b.tf": 'resource "google_container_cluster" "d" {\n  description = "old"\n}\n',
                },
            )
            head = _commit_files(
                repo,
                {
                    "clusters/dev/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\n  namespace: dev\ndata:\n  a: '2'\n",
                    "infra/a.tf": 'resource "google_container_cluster" "c" {\n  description = "new"\n}\n',
                    "infra/b.tf": 'resource "google_container_cluster" "d" {\n  description = "new"\n}\n',
                },
            )
            schema = {
                "provider_schemas": {
                    "google": {
                        "resource_schemas": {
                            "google_container_cluster": {"block": {"attributes": {"description": {"force_new": True}}}}
                        }
                    }
                }
            }
            with (
                mock.patch.object(render, "_extract_git_ref", side_effect=AssertionError("must not archive")),
                mock.patch.object(render, "_copy_working_paths", side_effect=AssertionError("must not copy")),
                mock.patch.object(render, "parse_provider_schema_force_new", wraps=render.parse_provider_schema_force_new) as parse_spy,
            ):
                out = render.render_changes(repo_dir=repo, base_ref=base, head_ref=head, provider_schema=schema)
            self.assertFalse(out["has_unknown"], out["errors"])
            self.assertEqual(parse_spy.call_count, 1)
            self.assertEqual(out["disruption"], "forces-new")
            self.assertEqual(out["objects_after"][0]["_source_root"], "clusters/dev")

    def test_streaming_archive_rejects_traversal_absolute_and_escaping_symlink(self) -> None:
        import tarfile

        for label, builder in (
            ("traversal", lambda: tarfile.TarInfo("../evil.txt")),
            ("absolute", lambda: tarfile.TarInfo("/etc/passwd")),
            (
                "symlink",
                lambda: self._make_link_info("sub/link", "../../../etc/passwd", tarfile.SYMTYPE),
            ),
        ):
            with self.subTest(case=label):
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w|") as tf:
                    info = builder()
                    if info.isfile():
                        data = b"x"
                        info.size = len(data)
                        tf.addfile(info, io.BytesIO(data))
                    else:
                        tf.addfile(info)
                buf.seek(0)
                fake_proc = mock.MagicMock()
                fake_proc.stdout = buf
                fake_proc.stderr = io.BytesIO(b"")
                fake_proc.returncode = 0
                fake_proc.wait.return_value = 0
                with tempfile.TemporaryDirectory() as tmp:
                    dest = Path(tmp) / "out"
                    dest.mkdir()
                    with mock.patch.object(render.subprocess, "Popen", return_value=fake_proc):
                        err = render._extract_git_ref(Path(tmp), "HEAD", dest)
                self.assertIn("unsafe archive member", err)

    @staticmethod
    def _make_link_info(name: str, target: str, link_type: bytes) -> Any:
        import tarfile

        info = tarfile.TarInfo(name)
        info.type = link_type
        info.linkname = target
        return info

    def test_render_bounds_and_oversized_patch_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_files = {f"f{i}.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c\n" for i in range(4)}
            base = _init_repo(repo, base_files)
            head = _commit_files(repo, {f"f{i}.yaml": f"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c{i}\n" for i in range(4)})

            too_many = render.render_changes(repo_dir=repo, base_ref=base, head_ref=head, max_changed_files=2)
            self.assertTrue(too_many["has_unknown"])
            self.assertTrue(any("4 changed files exceeds max_changed_files=2" in e and "wave PRs" in e for e in too_many["errors"]))

            # Oversized full patch (> 16 MiB) must not fail closed because --name-only/--numstat succeed.
            orig_git_run = render._git_run

            def _fake_git_run(repo_dir: Path, *args: str, **kwargs: Any) -> tuple[int, bytes, bytes, str]:
                if args[:2] == ("diff", "--no-color"):
                    return -1, b"", b"", "output exceeded 16777216 bytes"
                return orig_git_run(repo_dir, *args, **kwargs)

            with mock.patch.object(render, "_git_run", side_effect=_fake_git_run):
                ok = render.render_changes(repo_dir=repo, base_ref=base, head_ref=head)
            self.assertFalse(ok["has_unknown"], ok["errors"])
            self.assertTrue(ok.get("diff_truncated"))
            self.assertEqual(len(ok["changed_files"]), 4)
            self.assertEqual(ok["diff_stats"]["files"], 4)

        # max_render_targets and max_total_render_bytes and concurrent rendering.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            files = {
                "base/kustomization.yaml": "resources:\n  - cm.yaml\n",
                "base/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\ndata:\n  k: v1\n",
            }
            for i in range(3):
                files[f"overlays/o{i}/kustomization.yaml"] = "resources:\n  - ../../base\n"
            base = _init_repo(repo, files)
            head = _commit_files(repo, {"base/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\ndata:\n  k: v2\n"})

            capped = render.render_changes(repo_dir=repo, base_ref=base, head_ref=head, max_render_targets=2)
            self.assertTrue(capped["has_unknown"])
            self.assertTrue(any("exceeds max_render_targets=2" in e and "wave PRs" in e for e in capped["errors"]))

            with mock.patch.object(render, "render_kustomize_dir", return_value=("apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\ndata:\n  big: " + "x" * 2000 + "\n", "")):
                byte_capped = render.render_changes(
                    repo_dir=repo,
                    base_ref=base,
                    head_ref=head,
                    max_render_targets=10,
                    max_total_render_bytes=5000,
                    max_workers=2,
                )
            self.assertTrue(byte_capped["has_unknown"])
            self.assertTrue(any("max_total_render_bytes=5000" in e for e in byte_capped["errors"]))

    def test_kustomize_discovery_skipped_when_no_candidates_and_hcl_parse_linear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(repo, {"main.tf": 'resource "google_container_cluster" "c" {\n  description = "a"\n}\n'})
            head = _commit_files(repo, {"main.tf": 'resource "google_container_cluster" "c" {\n  description = "b"\n}\n'})
            with mock.patch.object(render, "_find_kustomize_roots_git", side_effect=AssertionError("should skip")):
                out = render.render_changes(repo_dir=repo, base_ref=base, head_ref=head)
            self.assertFalse(out["has_unknown"])

        lines = [f'  k{i} = "v{i}"\r\n' for i in range(1500)]
        lines.append('  nested "lbl" {\r\n    inner = 42\r\n  }\r\n')
        parsed = render._parse_hcl_body("".join(lines))
        self.assertEqual(parsed["k0"], "v0")
        self.assertEqual(parsed["k1499"], "v1499")
        self.assertEqual(parsed["nested.inner"], 42)

    def test_pdb_overlay_isolation_and_detail_caps(self) -> None:
        rendered = {
            "objects_after": [
                {
                    "kind": "PodDisruptionBudget",
                    "metadata": {"name": "api-pdb", "namespace": "prod"},
                    "spec": {"minAvailable": 2, "selector": {"matchLabels": {"app": "api"}}},
                    "_source_root": "overlays/cluster-a",
                },
                {
                    "kind": "Deployment",
                    "metadata": {"name": "api", "namespace": "prod"},
                    "spec": {"replicas": 3, "template": {"metadata": {"labels": {"app": "api"}}}},
                    "_source_root": "overlays/cluster-a",
                },
                {
                    # Same namespace and label in a different cluster overlay must NOT cross-match.
                    "kind": "Deployment",
                    "metadata": {"name": "api", "namespace": "prod"},
                    "spec": {"replicas": 2, "template": {"metadata": {"labels": {"app": "api"}}}},
                    "_source_root": "overlays/cluster-b",
                },
            ]
        }
        res = invariants.evaluate_invariant("pdb_allows_disruption", rendered)
        self.assertEqual(res.status, "pass", res.detail)

        many_pods = {
            "objects_after": [
                {
                    "kind": "Pod",
                    "metadata": {"name": f"bad-pod-{i}", "namespace": "dev"},
                    "spec": {"hostNetwork": True},
                }
                for i in range(35)
            ]
        }
        bad = invariants.evaluate_invariant("no_privileged", many_pods)
        self.assertEqual(bad.status, "fail")
        self.assertIn("(+15 more)", bad.detail)
        self.assertLessEqual(len(bad.detail), invariants.MAX_DETAIL_CHARS)

        huge_pods = {
            "objects_after": [
                {
                    "kind": "Pod",
                    "metadata": {"name": f"bad-pod-{'x' * 250}-{i}", "namespace": "dev"},
                    "spec": {"hostNetwork": True},
                }
                for i in range(25)
            ]
        }
        huge_bad = invariants.evaluate_invariant("no_privileged", huge_pods)
        self.assertEqual(huge_bad.status, "fail")
        self.assertLessEqual(len(huge_bad.detail), invariants.MAX_DETAIL_CHARS)
        self.assertIn("truncated", huge_bad.detail)

    def test_format_preflight_markdown_ux_and_cap_and_cli_render_flags(self) -> None:
        from agentic.verify import gate

        res = contract.VerifyResult(
            mode=contract.MODE_PREFLIGHT,
            verdict=contract.VERDICT_FAIL,
            risk=contract.RiskSummary(
                level=contract.RISK_HIGH,
                supported=True,
                disruption=contract.DISRUPTION_IN_PLACE,
                reasons=("HOST_NAMESPACE_ACCESS: Pod sets hostNetwork=true",),
            ),
            rendered_formats=("yaml",),
            assertions=(
                contract.AssertionResult("no_privileged", contract.VERDICT_FAIL, "Pod/default/x sets hostNetwork=true"),
                contract.AssertionResult("pdb_allows_disruption", contract.VERDICT_PASS, "ok"),
            ),
            automerge_eligible=False,
            blockers=("assertion failed (no_privileged): Pod/default/x sets hostNetwork=true",),
        )
        md = gate.format_preflight_markdown(res)
        self.assertIn("## Verification Preflight: FAIL", md)
        self.assertIn("Merge decision (Verdict)", md)
        self.assertIn("Runtime disruption", md)
        self.assertIn("Risk level", md)
        self.assertNotIn("\u2014", md)
        self.assertLess(md.index("### Blockers"), md.index("### Checks Needing Attention"))
        self.assertIn("<details>\n<summary>", md)
        details_start = md.index("<details>")
        self.assertIn("automerge_eligible", md[details_start:])
        self.assertIn("HOST_NAMESPACE_ACCESS", md[details_start:])
        self.assertIn("pdb_allows_disruption", md[details_start:])
        self.assertNotIn("automerge_eligible", md[:details_start])

        # Cap at 60,000 chars with truncation notice.
        huge = contract.VerifyResult(
            mode=contract.MODE_PREFLIGHT,
            verdict=contract.VERDICT_FAIL,
            risk=contract.RiskSummary(level=contract.RISK_HIGH, supported=True, disruption=contract.DISRUPTION_IN_PLACE),
            rendered_formats=("yaml",),
            assertions=(contract.AssertionResult("no_privileged", contract.VERDICT_FAIL, "x" * 2000),),
            blockers=tuple(f"blocker-{i}: " + ("y" * 2000) for i in range(40)),
        )
        huge_md = gate.format_preflight_markdown(huge)
        self.assertLessEqual(len(huge_md), gate.MAX_PREFLIGHT_MARKDOWN_CHARS)
        self.assertIn("truncated at 60,000 characters", huge_md)

        # CLI verify render --summary --compact --out.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_repo(repo, {"cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\n"})
            head = _commit_files(repo, {"cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: b\n"})
            out_file = root / "render.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["render", "--repo", str(repo), "--base", base, "--head", head, "--summary", "--compact", "--out", str(out_file)])
            self.assertEqual(rc, 0)
            stdout_line = buf.getvalue().strip()
            self.assertNotIn("\n", stdout_line)
            summary = json.loads(stdout_line)
            self.assertEqual(summary["output_file"], str(out_file))
            self.assertNotIn("objects_after", summary)
            self.assertEqual(summary["objects_after_count"], 1)
            full = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(len(full["objects_after"]), 1)

    def test_killswitch_multi_repo_cursor_broker_and_notify(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sf = root / "dial.json"
            cursor = root / "cursor.json"
            repos_file = root / "repos.txt"
            repos_file.write_text("# comment\nacme/r1\nacme/r2\n", encoding="utf-8")
            calls: list[tuple[str, dict[str, Any]]] = []

            def _fake_call(verb: str, payload: dict[str, Any]) -> dict[str, Any]:
                calls.append((verb, payload))
                if payload["repository"] == "acme/r2" and len(calls) == 2:
                    return {"proposals_scanned": 0, "labels_removed": [], "statuses_reset": [], "errors": ["boom"]}
                return {"proposals_scanned": 1, "labels_removed": [], "statuses_reset": [], "errors": []}

            with (
                mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:9999"}),
                mock.patch("vcs_client.call", side_effect=_fake_call),
                mock.patch("gitops_workspace.get_managed_repos", return_value=["acme/r3"]),
                mock.patch.object(autonomy, "pause", wraps=autonomy.pause) as pause_spy,
            ):
                res = killswitch.run_killswitch(
                    repos_file=repos_file,
                    all_managed_repos=True,
                    execute=True,
                    state_file=sf,
                    state_cursor=cursor,
                    max_workers=1,
                    via_broker=True,
                )
            self.assertTrue(res["via_broker"])
            self.assertEqual(pause_spy.call_args.kwargs.get("notify_broker"), True)
            self.assertEqual(res["repos_total"], 3)
            self.assertEqual(res["repos_processed"], 3)
            self.assertEqual(res["repos_skipped"], 0)
            self.assertEqual(len(res["errors"]), 1)

            # Resume skips completed r1 and r3, retries only r2.
            calls.clear()
            with mock.patch("vcs_client.call", side_effect=_fake_call):
                res2 = killswitch.run_killswitch(
                    repos=["acme/r1", "acme/r2", "acme/r3"],
                    execute=True,
                    state_file=sf,
                    state_cursor=cursor,
                    max_workers=2,
                    via_broker=True,
                )
            self.assertEqual(res2["repos_skipped"], 2)
            self.assertEqual(res2["repos_processed"], 1)
            self.assertEqual([c[1]["repository"] for c in calls], ["acme/r2"])

    def test_clear_automerge_pagination_listing_skip_filter_backoff_and_draft(self) -> None:
        import vcs_broker
        from types import SimpleNamespace

        sha = "d" * 40
        sleeps: list[float] = []
        status_reads: list[str] = []
        list_pages: list[int] = []
        attempts = {"list": 0}

        class _PagedForge:
            name = "github"
            labels = True
            commit_statuses = True
            text_sets_labels = False

            def proposal_list(self, _api: Any, _repo: str, payload: dict[str, Any]) -> dict[str, Any]:
                attempts["list"] += 1
                if attempts["list"] == 1:
                    raise vcs_broker.WorkspaceError("slow down", status=429, code="FORGE_RATE_LIMITED")
                page = int(payload.get("page") or 1)
                list_pages.append(page)
                if page == 1:
                    return {
                        "proposals": [
                            {"number": 1, "author": "alice", "source": "feat/human", "labels": [], "sourceRevision": sha},
                            {"number": 2, "author": "bot", "source": "platform-agent/fix", "labels": [], "sourceRevision": sha},
                        ],
                        "truncated": True,
                    }
                return {
                    "proposals": [
                        {"number": 3, "author": "bob", "source": "feat/labeled", "labels": ["kube-agents:auto-merge"], "sourceRevision": sha},
                        {"number": 4, "author": "carol", "source": "feat/extra", "labels": [], "sourceRevision": sha},
                    ],
                    "truncated": True,
                }

            def commit_status_get(self, _api: Any, _repo: str, payload: dict[str, Any]) -> dict[str, Any]:
                status_reads.append(payload["revision"])
                return {"status": {"state": "pending"}}

            def proposal_update(self, _api: Any, _repo: str, payload: dict[str, Any]) -> dict[str, Any]:
                return {"proposal": payload}

        # Empty listing skips repo with 0 proposal_list calls.
        empty_listing = SimpleNamespace(
            scope=lambda f, r: ("github.com", r),
            read=lambda max_age=None, scope=None: {
                "repositories": [{"state": "listed", "proposals": [], "login": "bot"}]
            },
        )
        skipped = vcs_broker.clear_automerge_marks_for_forge(
            _PagedForge(), lambda *a, **k: {}, "acme/infra", proposal_listing=empty_listing
        )
        self.assertTrue(skipped["skipped_via_listing"])
        self.assertEqual(list_pages, [])

        # Paginated with cap=3, filters out #1 (human, no label, non-agent branch) before commit_status_get.
        res = vcs_broker.clear_automerge_marks_for_forge(
            _PagedForge(),
            lambda *a, **k: {},
            "acme/infra",
            max_proposals=3,
            viewer_login="bot",
            sleep=sleeps.append,
        )
        self.assertEqual(list_pages, [1, 2])
        self.assertTrue(res["truncated"])
        self.assertEqual(res["proposals_scanned"], 3)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(len(status_reads), 2)

        # ProposalListing externalProposals cap and includeExternal passthrough.
        import proposal_listing

        class _FakeF:
            name = "fake"
            hosts = ("forge.example",)

            def whoami(self, _api: Any) -> None:
                return None

            def proposal_list(self, _api: Any, _repo: str, payload: dict[str, Any]) -> dict[str, Any]:
                page = payload["page"]
                items = [
                    {
                        "number": (page - 1) * 100 + i + 1,
                        "author": "alice",
                        "source": f"feat/{i}",
                        "sourceRevision": sha,
                        "labels": [],
                        "updated": "2026-12-01T00:00:00Z",
                        "url": f"https://forge.example/p/{i}",
                    }
                    for i in range(100)
                ]
                return {"proposals": items, "truncated": page < 3}

        fake_f = _FakeF()
        pl = proposal_listing.ProposalListing(
            registry=SimpleNamespace(resolve=lambda loc: (fake_f, "acme/a")),
            transport_for=lambda f, r: SimpleNamespace(api=lambda *a, **k: None, whoami=lambda: "bot"),
            managed_repositories=lambda: ["fake:forge.example/acme/a"],
        )
        pl.run_pass()
        default_ans = pl.read()["repositories"][0]
        self.assertNotIn("externalProposals", default_ans)
        ext_ans = pl.read(include_external=True)["repositories"][0]
        self.assertEqual(len(ext_ans["externalProposals"]), proposal_listing.EXTERNAL_MAX_PER_REPO)
        self.assertTrue(ext_ans["externalTruncated"])
        self.assertEqual(
            set(ext_ans["externalProposals"][0].keys()),
            {"number", "source", "sourceRevision", "author", "labels", "updated", "url"},
        )


if __name__ == "__main__":
    unittest.main()
