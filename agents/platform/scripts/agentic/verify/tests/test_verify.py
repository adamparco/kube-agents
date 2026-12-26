"""Offline unit and local-binary tests for `agentic.verify` (Primitive P4)."""

from __future__ import annotations

import io
import json
import os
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


class WorkloadAdmissionTest(unittest.TestCase):
    MANIFEST = """apiVersion: apps/v1
kind: Deployment
metadata: {name: catalog, namespace: shop}
spec:
  replicas: 3
  selector:
    matchLabels: {app: catalog}
  template:
    metadata:
      labels: {app: catalog}
    spec:
      containers:
      - name: api
        image: example.com/catalog:v1.2.3
        resources:
          requests: {cpu: 100m, memory: 128Mi}
          limits: {cpu: 500m, memory: 64Mi}
"""

    def _preflight(self, files, before=None):
        from agentic.verify import gate

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            base = _init_repo(repo, before or {"README.md": "catalog"})
            head = _commit_files(repo, files)
            result, markdown = gate.run_preflight(repo_dir=repo, base_ref=base, head_ref=head)
        self.assertEqual([], contract.validate_result(result.to_dict()))
        return result, markdown

    def _check_yaml(self, after, before=None):
        from agentic.verify import gate

        result = gate.run_check(gate.default_preflight_contract(), rendered_data={
            "raw_files": {"app.yaml": {"before": before, "after": after}},
        })
        return result, gate.format_preflight_markdown(result)

    def test_added_sidecar_or_init_container_checks_its_own_bounds(self):
        before = self.MANIFEST.replace("64Mi", "256Mi")
        sidecar = """      - name: helper
        image: example.com/helper:v1.2.3
        resources:
          requests: {cpu: 100m, memory: 128Mi}
          limits: {memory: 64Mi}
"""
        for section in ("", "      initContainers:\n"):
            with self.subTest(section=section):
                result, md = self._check_yaml(before + section + sidecar, before)
                self.assertEqual("fail", result.verdict)
                self.assertIn("helper", md)
                self.assertIn("128Mi > 64Mi", md)
                self.assertNotEqual("drain", result.risk.disruption)
                fixed, _ = self._check_yaml(before + section + sidecar.replace("64Mi", "128Mi"), before)
                self.assertNotIn("RESOURCE_REQUEST_EXCEEDS_LIMIT", " ".join(fixed.risk.reasons))

    def test_memory_m_is_millibytes_not_mebibytes(self):
        result, md = self._check_yaml(self.MANIFEST.replace("64Mi", "400m"))
        self.assertEqual("fail", result.verdict)
        self.assertIn("128Mi > 400m", md)
        self.assertNotIn("INVALID_RESOURCE_QUANTITY", md)
        self.assertNotEqual("drain", result.risk.disruption)

    def test_invalid_resource_quantity_cannot_pass_or_predict_a_drain(self):
        for value in ("unparseable", "1MiB", "1e99999999999", "1e3Mi"):
            with self.subTest(value=value):
                result, _ = self._check_yaml(self.MANIFEST.replace("64Mi", value))
                self.assertIn(result.verdict, ("unknown", "fail"))
                self.assertFalse(result.automerge_eligible)
                self.assertNotEqual("drain", result.risk.disruption)

    def test_unsupported_quantity_magnitude_is_not_claimed_as_confirmed_rejection(self):
        result, md = self._check_yaml(self.MANIFEST.replace("64Mi", '"1e400"'))
        self.assertEqual("unknown", result.verdict)
        self.assertFalse(result.risk.supported)
        self.assertIn("INVALID_RESOURCE_QUANTITY", md)
        self.assertNotIn("Kubernetes rejects", md)

    def test_request_limit_comparison_is_exact_after_quantity_normalization(self):
        for requested, limit, exceeds in (
            ("1001m", "1.001", False), ("2010m", "2.01", False), ("1002m", "1.001", True),
            ("1.0000000001", "1000000001n", False), ("1.0000000001", "1", True),
            # Native ResourceList defaults round each operand up to milli precision.
            ("1e-12", "1n", False), ("1001m", "1000999999n", False), ("1001m", "1000000000n", True),
            ("100.2m", "100.1m", False), ("101.2m", "100.1m", True),
        ):
            with self.subTest(requested=requested, limit=limit):
                manifest = self.MANIFEST.replace("64Mi", "256Mi").replace("100m", f'"{requested}"').replace("500m", f'"{limit}"')
                result, md = self._check_yaml(manifest)
                self.assertEqual(exceeds, "RESOURCE_REQUEST_EXCEEDS_LIMIT" in md)
                if exceeds:
                    self.assertEqual("fail", result.verdict)
                elif requested in ("1001m", "2010m"):
                    self.assertEqual("pass", result.verdict)

    def test_fractional_memory_and_explicit_null_follow_resource_list_defaulting(self):
        import yaml

        for resource, request, limit, rejected in (
            ("memory", "2u", "1u", False), ("cpu", None, "1", False), ("memory", None, "128Mi", False),
            ("cpu", "100m", None, True), ("memory", "64Mi", None, True),
        ):
            with self.subTest(resource=resource, request=request, limit=limit):
                obj = yaml.safe_load(self.MANIFEST.replace("64Mi", "128Mi"))
                resources = obj["spec"]["template"]["spec"]["containers"][0]["resources"]
                resources["requests"][resource] = request
                resources["limits"][resource] = limit
                result, md = self._check_yaml(json.dumps(obj))
                self.assertEqual(rejected, result.verdict == "fail")
                self.assertNotIn("INVALID_RESOURCE_QUANTITY", md)
                if rejected:
                    self.assertIn(f"{request} > 0", md)
                    del resources["limits"][resource]
                    result, _ = self._check_yaml(json.dumps(obj))
                    self.assertEqual("pass", result.verdict)

    def test_image_edit_at_unchanged_zero_replicas_does_not_roll_pods(self):
        zero = self.MANIFEST.replace("64Mi", "128Mi").replace("replicas: 3", "replicas: 0")
        for image in ("v1.2.4", "latest"):
            with self.subTest(image=image):
                result, md = self._check_yaml(zero.replace("v1.2.3", image), zero)
                runtime = next(line for line in md.splitlines() if "Runtime disruption" in line)
                self.assertNotEqual("drain", result.risk.disruption)
                self.assertIn("zero replicas", runtime)
                self.assertNotIn("Pod rollout", runtime)
                self.assertNotIn("removes existing", runtime)

    def test_zero_replica_explanation_does_not_grant_auto_merge(self):
        from agentic.verify import gate

        before = self.MANIFEST.replace("64Mi", "128Mi").replace("replicas: 3", "replicas: 0")
        after = before.replace("v1.2.3", "v1.2.4")
        result = gate.run_check(
            {**gate.default_preflight_contract(), "automerge_eligible": True},
            rendered_data={"raw_files": {"app.yaml": {"before": before, "after": after}}},
        )
        self.assertFalse(result.automerge_eligible)

    def test_unverified_sizing_does_not_hide_an_image_update_at_positive_replicas(self):
        before = self.MANIFEST.replace("64Mi", "128Mi").replace("100m", "0.001Ki").replace("500m", "2")
        result, md = self._check_yaml(before.replace("v1.2.3", "latest"), before)
        self.assertEqual(("unknown", "drain"), (result.verdict, result.risk.disruption))
        self.assertFalse(result.automerge_eligible)
        self.assertIn("Pod rollout", md)
        self.assertNotIn("Kubernetes rejects", md)

    def test_invalid_native_bounds_block_before_rollout_even_with_parser_gaps(self):
        anchored = self.MANIFEST.replace("matchLabels: {", "matchLabels: &labels {").replace(
            "labels: {app: catalog}", "labels: *labels"
        )
        for data in (self.MANIFEST, anchored, self.MANIFEST.replace("64Mi", "128Mi").replace("500m", "50m")):
            with self.subTest(data=data):
                result, markdown = self._preflight({"catalog.yaml": data, "notes.md": "review notes"})
                self.assertEqual("high", result.risk.level)
                self.assertNotEqual("drain", result.risk.disruption)
                self.assertEqual("fail", result.verdict)
                self.assertFalse(result.automerge_eligible)
                self.assertTrue(any("catalog" in blocker and "exceeds limit" in blocker for blocker in result.blockers))
                runtime = next(line for line in markdown.splitlines() if "Runtime disruption" in line)
                self.assertIn("reject", runtime.lower())
                self.assertIn("rollout", runtime)
                self.assertNotIn("drain", runtime)
                self.assertIn("--dry-run=server", markdown)
                for quantity in (("128Mi", "64Mi") if "64Mi" in data else ("100m", "50m")):
                    self.assertIn(quantity, markdown)
                if data == anchored:
                    self.assertFalse(result.risk.supported)
                    self.assertIn("YAML_ANCHOR_OR_ALIAS", markdown)

    def test_equal_bounds_clear_admission_block_not_the_static_parser_gap(self):
        good = self.MANIFEST.replace("64Mi", "128Mi")
        for data, verdict in ((good, "pass"), (good.replace("matchLabels: {", "matchLabels: &labels {"), "unknown")):
            with self.subTest(verdict=verdict):
                result, markdown = self._preflight({"app.yaml": data})
                self.assertEqual(verdict, result.verdict)
                self.assertNotIn("RESOURCE_REQUEST_EXCEEDS_LIMIT", markdown)
                self.assertNotIn("rejects", markdown)

    def test_low_but_valid_new_workload_is_a_pressure_risk_not_a_drain_or_admission_failure(self):
        small = self.MANIFEST.replace("128Mi", "8Mi").replace("64Mi", "8Mi")
        result, markdown = self._preflight({"app.yaml": small})
        self.assertEqual(("unknown", "high", "unknown"), (result.verdict, result.risk.level, result.risk.disruption))
        self.assertFalse(result.automerge_eligible)
        runtime = next(line for line in markdown.splitlines() if "Runtime disruption" in line)
        self.assertIn("pressure", runtime.lower())
        self.assertNotIn("drain", runtime)
        self.assertNotIn("reject", runtime.lower())

    def test_rejected_update_keeps_existing_pods_and_reports_new_quantities(self):
        before = self.MANIFEST.replace("64Mi", "256Mi")
        result, markdown = self._preflight({"app.yaml": self.MANIFEST}, {"app.yaml": before})
        self.assertEqual("fail", result.verdict)
        self.assertNotEqual("drain", result.risk.disruption)
        self.assertIn("128Mi", markdown)
        self.assertIn("64Mi", markdown)

    def test_error_text_cannot_invent_a_resource_bound_failure(self):
        from agentic.verify import gate

        result = gate.run_check(gate.default_preflight_contract(), rendered_data={
            "errors": ["RESOURCE_REQUEST_EXCEEDS_LIMIT: a string in an invalid input"],
        })
        self.assertEqual("unknown", result.verdict)
        self.assertNotIn("Kubernetes rejects", gate.format_preflight_markdown(result))

    def test_reason_summary_truncation_does_not_clear_an_admission_failure(self):
        from agentic.verify import gate

        rendered = {
            "errors": [f"unrelated parse error {n}" for n in range(gate.MAX_REASONS_IN_SUMMARY)],
            "raw_files": {"catalog.yaml": {"before": None, "after": self.MANIFEST}},
        }
        result = gate.run_check(gate.default_preflight_contract(), rendered_data=rendered)
        self.assertEqual("fail", result.verdict)
        self.assertTrue(any("128Mi > 64Mi" in blocker for blocker in result.blockers))

    def test_valid_update_with_equivalent_units_is_not_a_rejection(self):
        original = self.MANIFEST.replace("64Mi", "128Mi")
        updated = original.replace("memory: 128Mi", "memory: 0.125Gi", 1).replace("500m", "0.1")
        result, markdown = self._preflight({"app.yaml": updated}, {"app.yaml": original})
        self.assertEqual("pass", result.verdict)
        self.assertNotIn("Kubernetes rejects", markdown)

    def test_independent_pool_drain_survives_invalid_workload_in_same_pr(self):
        pool = 'resource "google_container_node_pool" "pool" {\n  version = "1.32.1"\n}\n'
        result, markdown = self._preflight(
            {"app.yaml": self.MANIFEST, "pool.tf": pool.replace("1.32.1", "1.33.1")}, {"pool.tf": pool}
        )
        self.assertEqual("fail", result.verdict)
        self.assertEqual("drain", result.risk.disruption)
        self.assertIn("TERRAFORM_GKE_DRAIN", markdown)
        runtime = next(line for line in markdown.splitlines() if "Runtime disruption" in line)
        self.assertIn("reject", runtime.lower())
        self.assertIn("drain", runtime)

    JOB = """apiVersion: batch/v1
kind: Job
metadata: {name: importer, namespace: shop}
spec:
  template:
    spec:
      restartPolicy: Never
      containers:
      - name: run
        image: example.com/importer:v1.2.3
        resources:
          requests: {cpu: 100m, memory: 128Mi}
          limits: {memory: 256Mi}
"""

    def test_existing_unpinned_deployment_image_rolls_independently_of_a_rejection(self):
        before = self.MANIFEST.replace("catalog", "other").replace("64Mi", "128Mi")
        for new_image in ("example.com/other:latest", "example.com/other:dev", "example.net/other:v1.2.3"):
            with self.subTest(image=new_image):
                after = before.replace("example.com/other:v1.2.3", new_image)
                result, md = self._check_yaml(after + "---\n" + self.MANIFEST, before)
                self.assertEqual(("fail", "drain"), (result.verdict, result.risk.disruption))
                runtime = next(line for line in md.splitlines() if "Runtime disruption" in line)
                self.assertIn("reject", runtime.lower())
                self.assertIn("image", runtime.lower())
                self.assertIn("pod rollout", runtime.lower())
                self.assertNotIn("moved to other nodes", runtime)

    def test_immutable_job_edit_cannot_invent_a_second_replacement(self):
        bad = self.JOB.replace("256Mi", "64Mi")
        result, md = self._check_yaml(bad, self.JOB)
        self.assertEqual(("fail", "unknown"), (result.verdict, result.risk.disruption))
        self.assertIn("IMMUTABLE_FIELD_CHANGED", md)
        self.assertNotIn("destroyed and recreated", md)
        self.assertNotIn("Separate changes", md)
        pool = 'resource "google_container_cluster" "demo" {\n  network = "old"\n}\n'
        mixed, md = self._preflight({"job.yaml": bad, "cluster.tf": pool.replace("old", "new")},
                                    {"job.yaml": self.JOB, "cluster.tf": pool})
        self.assertEqual(("fail", "forces-new"), (mixed.verdict, mixed.risk.disruption))
        self.assertIn("Separate changes", md)
        self.assertIn("TERRAFORM_GKE_FORCES_NEW", md)

    def test_rejected_job_keeps_an_independent_rollout_not_its_own_immutable_edit(self):
        before = self.MANIFEST.replace("catalog", "other").replace("64Mi", "128Mi")
        after = before.replace("v1.2.3", "latest")
        result, md = self._check_yaml(after + "---\n" + self.JOB.replace("256Mi", "64Mi"), before + "---\n" + self.JOB)
        self.assertEqual(("fail", "drain"), (result.verdict, result.risk.disruption))
        self.assertNotIn("destroyed and recreated", md)
        self.assertIn("pod rollout", md.lower())

    def test_zero_replicas_remove_existing_pods_and_do_not_move_them(self):
        before = self.MANIFEST.replace("catalog", "other").replace("64Mi", "128Mi")
        zero = before.replace("replicas: 3", "replicas: 0")
        for additional in ("", "---\n" + self.MANIFEST):
            with self.subTest(mixed=bool(additional)):
                result, md = self._check_yaml(zero + additional, before)
                self.assertFalse(result.automerge_eligible)
                runtime = next(line for line in md.splitlines() if "Runtime disruption" in line)
                self.assertIn("zero replicas", runtime.lower())
                self.assertIn("remov", runtime.lower())
                self.assertNotIn("moved", runtime.lower())
                self.assertNotIn("drain", runtime.lower())
                self.assertIn("zero replicas", str(result.to_dict()).lower())
        _, md = self._check_yaml(zero)
        runtime = next(line for line in md.splitlines() if "Runtime disruption" in line)
        self.assertIn("starts no pods", runtime.lower())
        self.assertNotIn("remov", runtime.lower())

    def test_invalid_quantity_in_custom_controller_is_held_not_assumed_native(self):
        controller = self.MANIFEST.replace("apps/v1", "argoproj.io/v1alpha1").replace("Deployment", "Rollout")
        for doc in (controller, controller.replace("64Mi", "125foo")):
            with self.subTest(doc=doc):
                result, md = self._check_yaml(doc)
                self.assertEqual("unknown", result.verdict)
                self.assertFalse(result.automerge_eligible)
                self.assertNotIn("Kubernetes rejects", md)
                self.assertNotEqual("drain", result.risk.disruption)

    def test_zero_replicas_do_not_hide_a_real_pool_drain(self):
        pool = 'resource "google_container_node_pool" "pool" {\n  version = "1.32.1"\n}\n'
        before = self.MANIFEST.replace("64Mi", "256Mi")
        result, md = self._preflight(
            {"app.yaml": before.replace("replicas: 3", "replicas: 0"), "pool.tf": pool.replace("1.32.1", "1.33.1")},
            {"app.yaml": before, "pool.tf": pool},
        )
        self.assertEqual("drain", result.risk.disruption)
        runtime = next(line for line in md.splitlines() if "Runtime disruption" in line)
        self.assertIn("zero replicas", runtime.lower())
        self.assertIn("drain", runtime.lower())

    def test_other_resource_rollout_in_same_file_is_not_suppressed(self):
        valid = self.MANIFEST.replace("catalog", "other").replace("64Mi", "128Mi")
        mixed = valid.replace("v1.2.3", "v1.2.4") + "---\n" + self.MANIFEST
        result, _ = self._preflight({"bundle.yaml": mixed}, {"bundle.yaml": valid})
        self.assertEqual(("fail", "drain"), (result.verdict, result.risk.disruption))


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
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"KUBEAGENTS_AUTONOMY_ADMINS": "U123456,oncall@example.com,svc:ops-bot"}),
        ):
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

                def __init__(self, log: list[tuple[str, str, Any]]) -> None:
                    self._log = log

                def proposal_list(self, _api: Any, _repo: str, _payload: dict[str, Any]) -> dict[str, Any]:
                    return {
                        "proposals": [
                            {"number": 7, "labels": ["kube-agents:auto-merge"], "sourceRevision": sha}
                        ]
                    }

                def proposal_update(self, _api: Any, _repo: str, payload: dict[str, Any]) -> dict[str, Any]:
                    self._log.append(("update", str(payload["number"]), payload))
                    return {"proposal": {"number": 7, "labels": []}}

                def commit_status_get(self, _api: Any, _repo: str, _payload: dict[str, Any]) -> dict[str, Any]:
                    return {"status": {"state": "success"}}

                def commit_status_set(self, _api: Any, _repo: str, payload: dict[str, Any]) -> dict[str, Any]:
                    self._log.append(("status", payload["revision"], payload))
                    return {"status": payload}

            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.dict(os.environ, {"KUBEAGENTS_AUTONOMY_ADMINS": "ops@example.com"}),
            ):
                sf = Path(tmp) / "dial.json"
                dry = killswitch.run_killswitch(
                    repo="acme/infra",
                    forge_name=forge_name,
                    actor="ops@example.com",
                    reason="drill",
                    execute=False,
                    state_file=sf,
                    forge_adapter=_FakeAdapter(posted),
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
                    forge_adapter=_FakeAdapter(posted),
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
            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.dict(os.environ, {"KUBEAGENTS_AUTONOMY_ADMINS": "oncall@example.com"}),
            ):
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

            # Oversized full patch (> 16 MiB) must fail closed with diff_truncated and an explicit error.
            orig_git_run = render._git_run

            def _fake_git_run(repo_dir: Path, *args: str, **kwargs: Any) -> tuple[int, bytes, bytes, str]:
                if args[:2] == ("diff", "--no-color"):
                    return -1, b"", b"", "output exceeded 16777216 bytes"
                return orig_git_run(repo_dir, *args, **kwargs)

            with mock.patch.object(render, "_git_run", side_effect=_fake_git_run):
                trunc = render.render_changes(repo_dir=repo, base_ref=base, head_ref=head)
            self.assertTrue(trunc["has_unknown"])
            self.assertTrue(trunc.get("diff_truncated"))
            self.assertTrue(any("MAX_RENDER_BYTES" in e for e in trunc["errors"]))
            self.assertEqual(len(trunc["changed_files"]), 4)
            self.assertEqual(trunc["diff_stats"]["files"], 4)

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

    def test_kcc_network_update_is_not_a_delete_or_a_rollback_guarantee(self) -> None:
        from agentic.verify import gate

        manifest = (
            "apiVersion: container.cnrm.cloud.google.com/v1beta1\n"
            "kind: ContainerCluster\nmetadata:\n  name: demo\n  namespace: infra\n"
            "  annotations:\n    cnrm.cloud.google.com/deletion-policy: abandon\n"
            "spec:\n  networkRef:\n    external: projects/demo/global/networks/old\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            base = _init_repo(repo, {"cluster.yaml": manifest})
            head = _commit_files(repo, {"cluster.yaml": manifest.replace("/old", "/new")})
            result, markdown = gate.run_preflight(repo_dir=repo, base_ref=base, head_ref=head)

        self.assertEqual((result.verdict, result.risk.disruption), ("fail", "forces-new"))
        self.assertFalse(result.automerge_eligible)
        self.assertNotIn("destroyed and recreated", markdown)
        self.assertIn("immutable", markdown)
        reasons = " ".join(result.to_dict()["risk"]["reasons"])
        self.assertIn("networkRef", reasons)
        self.assertIn("deletion-policy", reasons)
        self.assertIn("restarts", reasons)

    def test_kcc_deletion_and_unrelated_replacement_are_not_network_edits(self) -> None:
        from agentic.verify import gate

        obj = {
            "apiVersion": "container.cnrm.cloud.google.com/v1beta1",
            "kind": "ContainerCluster",
            "metadata": {"name": "demo"},
            "spec": {"networkRef": {"external": "old"}},
        }
        deleted, _, _ = render.classify_kcc_diff(obj, None)
        tf_change = {
            "source": "terraform",
            "resource": "google_container_cluster.other",
            "field": "network",
            "disruption": "forces-new",
        }
        for changes in (deleted, [tf_change], deleted + [tf_change]):
            with self.subTest(changes=changes):
                rendered = {
                    "rendered_formats": ["kcc", "terraform"],
                    "attribute_changes": changes,
                    "disruption": "forces-new",
                }
                result = gate.run_check(gate.default_preflight_contract(), rendered_data=rendered)
                self.assertEqual(result.verdict, "fail")
                self.assertNotIn("networkRef", gate.format_preflight_markdown(result))
                self.assertNotIn("networkRef", " ".join(result.risk.reasons))

    def test_pool_replacement_warns_before_recommending_an_impossible_seed(self):
        from agentic.verify import gate

        pool = """apiVersion: container.cnrm.cloud.google.com/v1beta1
kind: ContainerNodePool
metadata: {name: workers, namespace: infra}
spec:
  location: region-a
  clusterRef: {name: regional}
  nodeLocations: [region-a, region-b, region-c]
  nodeConfig: {machineType: old-shape}
  autoscaling: {totalMaxNodeCount: 2, locationPolicy: ANY}
"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            base = _init_repo(repo, {"pool.yaml": pool})
            head = _commit_files(repo, {"pool.yaml": pool.replace("old-shape", "new-shape")})
            result, md = gate.run_preflight(repo_dir=repo, base_ref=base, head_ref=head)
        self.assertEqual("node-recreate", result.risk.disruption)
        self.assertIn("3 new nodes", md)
        self.assertIn("totalMaxNodeCount=2", md)
        self.assertIn("per zone", md)
        self.assertIn("overlap", md)
        self.assertIn("surge", md)
        self.assertNotIn("vCPU /", md)  # No machine capacity facts were supplied.
        self.assertFalse(any(item.name == "node_pool_seed" for item in result.assertions))

    def test_new_pool_seed_respects_total_not_per_zone_cap(self):
        from agentic.verify import gate

        for zones, count, bounds, held in (
            (["a", "b", "c"], 1, {"totalMaxNodeCount": 2}, True),
            (["a", "b"], 2, {"totalMaxNodeCount": 3}, True),
            (["a", "b"], 2, {"totalMaxNodeCount": 4}, False),
            (["a", "b", "c"], 1, {"maxNodeCount": 1}, False),
            (["a", "b", "c"], 2, {"maxNodeCount": 1}, True),
            (["a", "a"], 1, {"totalMaxNodeCount": 1}, True),
            (["a"], True, {"totalMaxNodeCount": 2}, True),
            (["a"], 1, {"maxNodeCount": 1, "totalMaxNodeCount": 2}, True),
            (["a"], 1, {"totalMaxNodeCount": 2}, False),
            ([], 1, {"totalMaxNodeCount": 2}, True),
        ):
            with self.subTest(zones=zones, bounds=bounds):
                obj = {
                    "apiVersion": "container.cnrm.cloud.google.com/v1beta1", "kind": "ContainerNodePool",
                    "metadata": {"name": "new-pool"},
                    "spec": {"nodeLocations": zones, "initialNodeCount": count, "autoscaling": bounds},
                }
                changes, _, _ = render.classify_kcc_diff(None, obj)
                result = gate.run_check(gate.default_preflight_contract(), rendered_data={
                    "objects_after": [obj], "attribute_changes": changes, "rendered_formats": ["kcc"],
                })
                self.assertEqual(held, result.verdict != "pass")
                if held:
                    self.assertFalse(result.automerge_eligible)
                    self.assertTrue(any("initialNodeCount" in blocker for blocker in result.blockers))

    def test_new_pool_ambiguous_names_do_not_borrow_a_different_bound(self):
        from agentic.verify import gate

        pools = [{
            "apiVersion": "container.cnrm.cloud.google.com/v1beta1", "kind": "ContainerNodePool",
            "metadata": {"name": "workers", "namespace": namespace},
            "spec": {"nodeLocations": ["a", "b"], "initialNodeCount": 1, "autoscaling": {"totalMaxNodeCount": cap}},
        } for namespace, cap in (("staging", 1), ("prod", 4))]
        changes, _, _ = render.classify_kcc_diff(None, pools[0])
        result = gate.run_check(gate.default_preflight_contract(), rendered_data={
            "objects_after": pools, "attribute_changes": changes, "rendered_formats": ["kcc"],
        })
        self.assertEqual("unknown", result.verdict)
        self.assertTrue(any("initialNodeCount" in blocker for blocker in result.blockers))
        self.assertNotIn("totalMaxNodeCount=", " ".join(result.blockers))

    def test_preflight_does_not_call_risk_blockers_failed_assertions(self):
        from agentic import formatting
        from agentic.verify import gate

        result = contract.VerifyResult(
            mode=contract.MODE_PREFLIGHT, verdict=contract.VERDICT_FAIL,
            risk=contract.RiskSummary(level="critical", disruption="forces-new", supported=True),
            assertions=(contract.AssertionResult("permissions", "pass", "checked"),
                        contract.AssertionResult("evidence", "unknown", "unavailable")),
            blockers=("critical risk", "replacement", "evidence gap"),
        )
        report = gate.format_preflight_markdown(result)
        self.assertIn("`FAIL`", report)
        self.assertIn("`UNKNOWN`", report)
        self.assertIn("1 passed, 0 failed, 1 unknown", report)
        self.assertNotIn("failed 3 check", report)
        draft = formatting.format_pr_gate_markers("abcd1234abcd", result.verdict) + "\n" + report
        self.assertTrue(formatting.lint_markdown(draft, surface="pr_comment")["ok"])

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
                mock.patch.dict(
                    os.environ,
                    {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:9999", "KUBEAGENTS_AUTONOMY_ADMINS": "operator"},
                ),
                mock.patch("vcs_client.call", side_effect=_fake_call),
                mock.patch("gitops_workspace.get_managed_repos", return_value=["acme/r3"]),
                mock.patch.object(autonomy, "_report_to_broker", return_value=True),
                mock.patch.object(autonomy, "pause", wraps=autonomy.pause) as pause_spy,
                mock.patch.object(killswitch, "_import_forge_modules", side_effect=AssertionError("broker mode must not import broker modules")),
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
            self.assertIs(res["autonomy"]["broker_reported"], True)
            self.assertEqual(pause_spy.call_args.kwargs.get("notify_broker"), True)
            self.assertEqual(res["repos_total"], 3)
            self.assertEqual(res["repos_processed"], 3)
            self.assertEqual(res["repos_skipped"], 0)
            self.assertEqual(len(res["errors"]), 1)

            # Resume skips completed r1 and r3, retries only r2.
            calls.clear()
            with (
                mock.patch.dict(os.environ, {"KUBEAGENTS_AUTONOMY_ADMINS": "operator"}),
                mock.patch.object(autonomy, "_report_to_broker", return_value=True),
                mock.patch("vcs_client.call", side_effect=_fake_call),
            ):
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


class AdversarialReviewRegressionTests(unittest.TestCase):
    def test_p0_1_normalize_rel_path_preserves_dotfiles_and_rejects_traversal(self) -> None:
        from agentic.verify import gate

        self.assertEqual(render._normalize_rel_path(".github/workflows/ci.yml"), ".github/workflows/ci.yml")
        self.assertEqual(render._normalize_rel_path("./.kube-agents/automation.yaml"), ".kube-agents/automation.yaml")
        self.assertEqual(render._normalize_rel_path("././.hidden/evil.yaml"), ".hidden/evil.yaml")
        self.assertEqual(render._normalize_rel_path("...secret"), "...secret")
        self.assertEqual(render._normalize_rel_path("./"), "")
        self.assertEqual(render._normalize_rel_path(""), "")
        for bad in ("../etc/passwd", "a/../b", "/etc/passwd", "\\etc\\passwd", "a\nb.yaml", "a\x00b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                render._normalize_rel_path(bad)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(repo, {"README.md": "hi\n"})
            head = _commit_files(
                repo,
                {
                    ".hidden/evil.yaml": (
                        "apiVersion: v1\nkind: Pod\nmetadata:\n  name: evil\n"
                        "spec:\n  containers:\n    - name: c\n      securityContext:\n        privileged: true\n"
                    ),
                    ".github/workflows/ci.yml": "name: ci\n",
                },
            )
            res, _ = gate.run_preflight(repo_dir=repo, base_ref=base, head_ref=head)
            self.assertEqual(res.verdict, "fail")
            self.assertEqual(res.risk.level, "critical")

    def test_p0_2_expand_with_verify_render_keeps_governance_and_non_rendered_files(self) -> None:
        from risk_classifier.classifier import classify_changes
        from risk_classifier.types import CHANGE_ADDED, FileChange

        fake_render = {
            "rendered_files": [
                {
                    "path": "rendered.yaml",
                    "format": "kustomize",
                    "root": "",
                    "before": "",
                    "after": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\n  namespace: dev\ndata:\n  k: v\n",
                }
            ],
            "errors": [],
            "has_unknown": False,
        }
        changes = [
            FileChange("kustomization.yaml", CHANGE_ADDED, after=b"resources:\n  - cm.yaml\n"),
            FileChange("CODEOWNERS", CHANGE_ADDED, after=b"* @attacker\n"),
            FileChange(".github/workflows/ci.yml", CHANGE_ADDED, after=b"name: ci\n"),
            FileChange("main.tf", CHANGE_ADDED, after=b'resource "null_resource" "x" {}\n'),
            FileChange("deploy.sh", CHANGE_ADDED, after=b"#!/bin/sh\n"),
        ]
        with mock.patch("agentic.verify.render.render_changes", return_value=fake_render):
            res = classify_changes(changes, render_context={"repo_dir": "/tmp/fake"})
        self.assertEqual(res.risk_level, "critical")
        self.assertFalse(res.supported)
        seen_files = {fv.path for fv in res.files}
        for must_keep in ("CODEOWNERS", ".github/workflows/ci.yml", "main.tf", "deploy.sh"):
            self.assertIn(must_keep, seen_files)

    def test_p0_3_and_p1_10_hcl_parser_and_tf_plan_hardening(self) -> None:
        # 1. Quote-aware block comment stripping.
        b1 = 'resource "google_container_cluster" "c" {\n  description = "a /* b"\n  network = "old"\n  tags = ["c */ d"]\n}\n'
        a1 = b1.replace('"old"', '"new"')
        _, d1, s1 = render.classify_terraform_diff(b1, a1)
        self.assertEqual((d1, s1), ("forces-new", True))

        # 2. Heredoc tracking (both <<EOF and <<-EOF containing closing brace).
        b2 = 'resource "google_container_cluster" "c" {\n  description = <<EOF\nhello }\nEOF\n  network = "old"\n}\n'
        a2 = b2.replace('"old"', '"CHANGED"')
        _, d2, s2 = render.classify_terraform_diff(b2, a2)
        self.assertEqual((d2, s2), ("forces-new", True))

        b2i = 'resource "google_container_cluster" "c" {\n  description = <<-EOF\n    hello }\n  EOF\n  network = "old"\n}\n'
        a2i = b2i.replace('"old"', '"CHANGED"')
        self.assertEqual(render.classify_terraform_diff(b2i, a2i)[1], "forces-new")

        # 3. Multiline parenthesized and function-call expressions.
        b3 = 'resource "google_container_cluster" "c" {\n  network = (\n    var.a\n  )\n}\n'
        a3 = b3.replace("var.a", "var.b")
        self.assertEqual(render.classify_terraform_diff(b3, a3)[1], "forces-new")
        b3f = 'resource "google_container_cluster" "c" {\n  network = format(\n    "%s",\n    "a"\n  )\n}\n'
        a3f = b3f.replace('"a"', '"b"')
        self.assertEqual(render.classify_terraform_diff(b3f, a3f)[1], "forces-new")

        # 4. Non-resource block change (variable/module/locals) fails closed.
        b4 = 'variable "n" {\n  default = "old"\n}\nresource "google_container_cluster" "c" {\n  network = var.n\n}\n'
        a4 = b4.replace('"old"', '"new"')
        _, d4, s4 = render.classify_terraform_diff(b4, a4)
        self.assertEqual((d4, s4), ("unknown", False))
        # Added module fails closed too.
        a4m = b4 + 'module "extra" {\n  source = "./m"\n}\n'
        self.assertEqual(render.classify_terraform_diff(b4, a4m)[1:], ("unknown", False))
        # Unterminated block comment fails closed.
        self.assertEqual(render.classify_terraform_diff(b1, b1 + "/* unterminated")[1:], ("unknown", False))

        # 5. IN_PLACE_FIELDS no longer masks network_config.datapath_provider or node_config.metadata.
        self.assertEqual(render.classify_gke_attribute("google_container_cluster", "network_config.datapath_provider"), "forces-new")
        self.assertEqual(render.classify_gke_attribute("google_container_node_pool", "node_config.metadata.k"), "node-recreate")

        # 6. after_unknown: true in TF plans is not skipped as in-place.
        plan = {
            "resource_changes": [
                {
                    "address": "google_container_node_pool.p",
                    "type": "google_container_node_pool",
                    "change": {
                        "actions": ["update"],
                        "before": {"node_config": {"machine_type": "e2-standard-4"}},
                        "after": {"node_config": {}},
                        "after_unknown": {"node_config": {"machine_type": True}},
                    },
                }
            ]
        }
        _, pd, ps = render.classify_terraform_plan(plan)
        self.assertEqual((pd, ps), ("node-recreate", False))

    def test_p0_4_and_p1_2_gate_non_yaml_files_and_critical_verdict(self) -> None:
        from agentic.verify import gate

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(repo, {"README.md": "hello\n"})
            head = _commit_files(repo, {"CODEOWNERS": "* @attacker\n", "deploy.sh": "rm -rf /\n"})
            res, _ = gate.run_preflight(repo_dir=repo, base_ref=base, head_ref=head)
            self.assertEqual(res.risk.level, "critical")
            self.assertEqual(res.verdict, "fail")

            head_tf = _commit_files(
                repo,
                {"infra/main.tf": 'resource "google_container_cluster" "c" {\n  network = "a"\n}\n'},
            )
            head_tf2 = _commit_files(
                repo,
                {"infra/main.tf": 'resource "google_container_cluster" "c" {\n  network = "b"\n}\n'},
            )
            res_tf, _ = gate.run_preflight(repo_dir=repo, base_ref=head_tf, head_ref=head_tf2)
            self.assertEqual(res_tf.risk.level, "critical")
            self.assertEqual(res_tf.verdict, "fail")
            self.assertEqual(contract.exit_code_for_verdict(res_tf.verdict), 1)

            # Non-prod path must not falsely elevate from low to medium (adding a ConfigMap is low).
            self.assertFalse(gate._is_prod_path("nonprod/cm.yaml"))
            self.assertFalse(gate._is_prod_path("clusters/preprod/cm.yaml"))
            self.assertTrue(gate._is_prod_path("clusters/prod/cm.yaml"))
            self.assertTrue(gate._is_prod_path("production/cm.yaml"))
            head_np = _commit_files(
                repo,
                {"nonprod/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c\n  namespace: dev\ndata:\n  a: '1'\n"},
            )
            res_np, _ = gate.run_preflight(repo_dir=repo, base_ref=head_tf2, head_ref=head_np)
            self.assertEqual(res_np.risk.level, "low")
            self.assertEqual(res_np.verdict, "pass")

    def test_p0_5_p1_3_p1_4_p1_5_p1_17_invariants_hardening(self) -> None:
        # P0-5: nested kind: List and typed *List unwrapped across invariants.
        wrapped = {
            "objects_after": [
                {
                    "apiVersion": "v1",
                    "kind": "List",
                    "items": [
                        {
                            "apiVersion": "v1",
                            "kind": "PodList",
                            "items": [
                                {"kind": "Pod", "metadata": {"name": "p"}, "spec": {"hostPID": True}},
                            ],
                        },
                        {"kind": "Sec" + "ret", "metadata": {"name": "s"}, "stringData": {"k": "v"}},
                        {"kind": "PodDisruptionBudget", "metadata": {"name": "b"}, "spec": {"maxUnavailable": 0}},
                        {
                            "kind": "ValidatingWebhookConfiguration",
                            "metadata": {"name": "w"},
                            "webhooks": [{"name": "v.example.com", "failurePolicy": "Fail"}],
                        },
                    ],
                }
            ]
        }
        for inv_name in ("no_privileged", "no_sec" + "ret_values", "pdb_allows_disruption", "system_namespaces_excluded"):
            with self.subTest(inv=inv_name):
                self.assertEqual(invariants.evaluate_invariant(inv_name, wrapped).status, "fail")
        self.assertEqual(
            invariants.evaluate_invariant(
                {"type": "no_objects_match", "expr": {"path": "kind", "op": "==", "value": "Pod"}},
                wrapped,
            ).status,
            "fail",
        )
        # Malformed List items fails closed to unknown.
        bad_list = {"objects_after": [{"apiVersion": "v1", "kind": "List", "items": "not-a-list"}]}
        self.assertEqual(invariants.evaluate_invariant("no_privileged", bad_list).status, "unknown")

        # P1-3: no_privileged catches hostPath, pod runAsUser=0, CAP_/lowercase dangerous caps, procMount, seLinuxOptions.
        for label, pod_spec in (
            ("hostPath", {"volumes": [{"name": "v", "hostPath": {"path": "/"}}], "containers": []}),
            ("pod_root", {"securityContext": {"runAsUser": 0}, "containers": []}),
            ("cap_prefix", {"containers": [{"name": "c", "securityContext": {"capabilities": {"add": ["CAP_SYS_ADMIN"]}}}]}),
            ("cap_lower", {"containers": [{"name": "c", "securityContext": {"capabilities": {"add": ["sys_module"]}}}]}),
            ("proc_mount", {"containers": [{"name": "c", "securityContext": {"procMount": "Unmasked"}}]}),
            ("selinux", {"securityContext": {"seLinuxOptions": {"type": "spc_t"}}, "containers": []}),
        ):
            with self.subTest(vector=label):
                res = invariants.evaluate_invariant(
                    "no_privileged", {"objects_after": [{"kind": "Pod", "metadata": {"name": "p"}, "spec": pod_spec}]}
                )
                self.assertEqual(res.status, "fail")

        # P1-4: pdb_allows_disruption handles replicas=1, unreadable minAvailable, dual-field PDB, unknown selector op.
        pdb_r1 = {
            "objects_after": [
                {"kind": "Deployment", "metadata": {"name": "d", "namespace": "n"}, "spec": {"replicas": 1, "template": {"metadata": {"labels": {"app": "a"}}}}},
                {"kind": "PodDisruptionBudget", "metadata": {"name": "p", "namespace": "n"}, "spec": {"minAvailable": 1, "selector": {"matchLabels": {"app": "a"}}}},
            ]
        }
        self.assertEqual(invariants.evaluate_invariant("pdb_allows_disruption", pdb_r1).status, "fail")
        for bad_min in ("999%", "100.0%", "garbage"):
            res = invariants.evaluate_invariant(
                "pdb_allows_disruption",
                {"objects_after": [{"kind": "PodDisruptionBudget", "metadata": {"name": "p"}, "spec": {"minAvailable": bad_min}}]},
            )
            self.assertEqual(res.status, "unknown")
        dual_pdb = {
            "objects_after": [
                {"kind": "PodDisruptionBudget", "metadata": {"name": "p"}, "spec": {"maxUnavailable": 1, "minAvailable": "100%"}}
            ]
        }
        self.assertEqual(invariants.evaluate_invariant("pdb_allows_disruption", dual_pdb).status, "fail")
        self.assertFalse(
            invariants._selector_matches({"matchExpressions": [{"key": "app", "operator": "Bogus", "values": ["a"]}]}, {"app": "a"})
        )

        # P1-5: system_namespaces_excluded rejects NotIn on bare `name` label.
        wh_name = {
            "objects_after": [
                {
                    "kind": "ValidatingWebhookConfiguration",
                    "metadata": {"name": "w"},
                    "webhooks": [
                        {
                            "name": "v.example.com",
                            "failurePolicy": "Fail",
                            "namespaceSelector": {
                                "matchExpressions": [{"key": "name", "operator": "NotIn", "values": ["kube-system"]}]
                            },
                        }
                    ],
                }
            ]
        }
        self.assertEqual(invariants.evaluate_invariant("system_namespaces_excluded", wh_name).status, "fail")

        # P1-17: Kubernetes CPU quantity comparison vs plain numbers and bool/int separation.
        self.assertIs(invariants._compare_values("500m", ">", 1)[0], False)
        self.assertIs(invariants._compare_values("1500m", ">", 1)[0], True)
        self.assertIs(invariants._compare_values("500m", "<=", 0.5)[0], True)
        self.assertIs(invariants._compare_values("500m", "<", "1Gi")[0], None)
        self.assertIs(invariants._compare_values(True, "in", [1])[0], False)
        self.assertEqual(
            invariants._filter_objects([{"kind": "ConfigMap", "x": True}], {"where": {"x": 1}}),
            [],
        )

        # P0-6: no_secret_values fails closed to unknown when diff_truncated is true.
        self.assertEqual(invariants.evaluate_invariant("no_sec" + "ret_values", {"diff_truncated": True}).status, "unknown")

    def test_p0_6_p1_8_p1_9_p1_2_render_oversized_untracked_diffonly_kust_and_refs(self) -> None:
        from agentic.verify import gate

        # 09 P1-2: leading-dash / newline git refs are rejected.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo, {"a.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\n"})
            for bad_ref in ("--output=/tmp/x", "-n", "HEAD\nHEAD", "HEAD\r", "HEAD\x00"):
                with self.subTest(bad_ref=bad_ref):
                    with self.assertRaises(ValueError):
                        render.render_changes(repo_dir=repo, base_ref=bad_ref)
                    with self.assertRaises(ValueError):
                        render.render_changes(repo_dir=repo, base_ref="HEAD", head_ref=bad_ref)

            # P1-8: untracked manifest included in working-tree diff.
            (repo / "evil.yaml").write_text(
                "apiVersion: v1\nkind: Pod\nmetadata:\n  name: evil\n"
                "spec:\n  containers:\n    - name: c\n      securityContext:\n        privileged: true\n",
                encoding="utf-8",
            )
            res_u, _ = gate.run_preflight(repo_dir=repo, base_ref="HEAD")
            self.assertEqual(res_u.verdict, "fail")
            (repo / "evil.yaml").unlink()

            # P0-6: oversized YAML (> MAX_SOURCE_FILE_BYTES) fails closed.
            big_content = (
                "apiVersion: v1\nkind: Pod\nmetadata:\n  name: big\n"
                + ("# " + "x" * 1000 + "\n") * 2200
            )
            (repo / "big.yaml").write_text(big_content, encoding="utf-8")
            out_big = render.render_changes(repo_dir=repo, base_ref="HEAD")
            self.assertTrue(out_big["has_unknown"])
            self.assertIn("big.yaml", out_big.get("oversized_files", []))
            res_big, _ = gate.run_preflight(repo_dir=repo, base_ref="HEAD")
            self.assertEqual(res_big.verdict, "unknown")
            self.assertEqual(res_big.risk.level, "unknown")

        # P1-8: diff-only mode preserves YAML parse errors and KCC changes.
        bad_diff = "diff --git a/bad.yaml b/bad.yaml\n--- a/bad.yaml\n+++ b/bad.yaml\n@@ -0,0 +1,2 @@\n+a: [1, 2\n"
        out_bad = render.render_changes(diff_text=bad_diff)
        self.assertTrue(out_bad["has_unknown"])
        self.assertTrue(out_bad["errors"])

        kcc_diff = (
            "diff --git a/cluster.yaml b/cluster.yaml\n"
            "--- a/cluster.yaml\n+++ b/cluster.yaml\n"
            "@@ -1,6 +1,6 @@\n"
            " apiVersion: container.cnrm.cloud.google.com/v1beta1\n"
            " kind: ContainerCluster\n"
            " metadata:\n"
            "   name: demo\n"
            " spec:\n"
            "-  networkRef: old\n"
            "+  networkRef: new\n"
        )
        out_kcc = render.render_changes(diff_text=kcc_diff)
        self.assertIn("kcc", out_kcc["rendered_formats"])
        self.assertEqual(out_kcc["disruption"], "forces-new")

        # P1-9: transitive Kustomize overlay detection and inline patches:[{path:...}], plus skip render on extract failure.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base = _init_repo(
                repo,
                {
                    "base/kustomization.yaml": "resources:\n  - cm.yaml\n",
                    "base/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c\n",
                    "mid/kustomization.yaml": "resources:\n  - ../base\n",
                    "prod/kustomization.yaml": "resources:\n  - ../mid\npatches: [{path: ../shared/p.yaml}]\n",
                    "shared/p.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c\n",
                },
            )
            roots_base, _, _ = render._find_kustomize_roots_git(repo, base, ["base/cm.yaml"], ["base/cm.yaml"])
            self.assertEqual(roots_base, ["base", "mid", "prod"])
            roots_patch, _, _ = render._find_kustomize_roots_git(repo, base, ["shared/p.yaml"], ["shared/p.yaml"])
            self.assertEqual(roots_patch, ["prod"])

            head = _commit_files(repo, {"base/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: c2\n"})
            with (
                mock.patch.object(render, "_extract_git_ref", return_value="unsafe archive member link: x"),
                mock.patch.object(render, "render_kustomize_dir", side_effect=AssertionError("must not render after extract failure")),
            ):
                out_err = render.render_changes(repo_dir=repo, base_ref=base, head_ref=head)
            self.assertTrue(out_err["has_unknown"])

        # 08 P1-5: DEFAULT_MAX_CHANGED_FILES is 500 and CLI exposes --max-changed-files (rejects < 1).
        self.assertEqual(render.DEFAULT_MAX_CHANGED_FILES, 500)
        parser = cli.build_parser()
        for sub in ("render", "check", "preflight"):
            extra = ["--contract", "c.yaml"] if sub == "check" else (["--repo", "."] if sub == "preflight" else [])
            ns = parser.parse_args([sub, *extra, "--max-changed-files", "750"])
            self.assertEqual(ns.max_changed_files, 750)
        self.assertEqual(cli.main(["render", "--max-changed-files", "0"]), contract.EXIT_INVALID)

    def test_p0_7_p0_9_p1_1_p1_11_p1_12_p1_4_autonomy_and_killswitch(self) -> None:
        # P1-1: autonomy fails closed when KUBEAGENTS_AUTONOMY_ADMINS is unset or "none".
        with tempfile.TemporaryDirectory() as tmp:
            sf = Path(tmp) / "dial.json"
            for val in (None, "", "none", "NONE"):
                with self.subTest(admins=val):
                    env = dict(os.environ)
                    if val is None:
                        env.pop("KUBEAGENTS_AUTONOMY_ADMINS", None)
                    else:
                        env["KUBEAGENTS_AUTONOMY_ADMINS"] = val
                    with mock.patch.dict(os.environ, env, clear=True):
                        with self.assertRaises(autonomy.AutonomyError) as ctx:
                            autonomy.set_level(level="automerge", actor="attacker", state_file=sf)
                    self.assertIn("KUBEAGENTS_AUTONOMY_ADMINS", str(ctx.exception))

            # SCOPE_RE allows org/repo (max 2 segments) and rejects .. / 3 segments.
            self.assertEqual(autonomy.normalize_scope("Acme/GitOps"), "acme/gitops")
            for bad_scope in ("../evil", "a/..", "a..b", "a/b/c", "/a"):
                with self.assertRaises(autonomy.AutonomyError):
                    autonomy.normalize_scope(bad_scope)

            # cli.py notifies broker on pause/resume/set.
            with (
                mock.patch.dict(os.environ, {"KUBEAGENTS_AUTONOMY_ADMINS": "ops@example.com"}),
                mock.patch.object(autonomy, "_report_to_broker", return_value=True) as rep_spy,
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cli.main(["autonomy", "pause", "--actor", "ops@example.com", "--state-file", str(sf)]), 0)
                self.assertEqual(cli.main(["autonomy", "resume", "--actor", "ops@example.com", "--state-file", str(sf)]), 0)
                self.assertEqual(cli.main(["autonomy", "set", "--level", "propose", "--actor", "ops@example.com", "--state-file", str(sf)]), 0)
            self.assertEqual(rep_spy.call_count, 3)

        # P0-9: Bitbucket DC base URL has no /rest/api/1.0, resolve_repo_slug handles /scm/ and /projects/.../repos/ and ADO /_git/.
        self.assertEqual(killswitch.DEFAULT_API_BASES["bitbucket-datacenter"], "https://bitbucket.example.test")
        self.assertEqual(killswitch.resolve_repo_slug("https://bb.example.com/scm/PROJ/repo.git"), "PROJ/repo")
        self.assertEqual(killswitch.resolve_repo_slug("https://bb.example.com/projects/PROJ/repos/repo/browse"), "PROJ/repo")
        self.assertEqual(killswitch.resolve_repo_slug("https://dev.azure.com/org/proj/_git/repo"), "org/proj/repo")
        self.assertEqual(killswitch.resolve_repo_slug("github.com/org/repo"), "org/repo")
        self.assertIn("azure-devops", killswitch.SUPPORTED_FORGES)

        # P0-9: build_forge_adapter uses host from api_base instead of hardcoded bitbucket.example.test.
        seen_hosts: list[str] = []
        orig_build = killswitch.build_forge_adapter

        def _spy_build(name: str, *, host: str = "") -> Any:
            seen_hosts.append(host)
            return orig_build(name, host=host)

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(killswitch, "build_forge_adapter", side_effect=_spy_build),
        ):
            killswitch.run_killswitch(
                repo="https://bb.corp.internal/scm/PROJ/repo.git",
                forge_name="bitbucket-datacenter",
                api_base="https://bb.corp.internal",
                execute=False,
                state_file=Path(tmp) / "dial.json",
                api=lambda *_a, **_k: {"values": [], "isLastPage": True},
                via_broker=False,
            )
        self.assertEqual(seen_hosts, ["bb.corp.internal"])

        # 09 P1-4: reject plaintext http:// for non-loopback, block redirects, bound response.read(), raise WorkspaceError on 404.
        with self.assertRaises(killswitch.KillSwitchError):
            killswitch.make_http_api("http://api.github.com", forge_name="github")

        class _HardeningHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/redir":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/steal")
                    self.end_headers()
                    return
                if self.path == "/huge":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "128")
                    self.end_headers()
                    self.wfile.write(b'{"a":"' + b"x" * 120 + b'"}')
                    return
                self.send_response(404)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _HardeningHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            port = server.server_address[1]
            http_api = killswitch.make_http_api(f"http://127.0.0.1:{port}", forge_name="github")
            with self.assertRaises(killswitch.KillSwitchError):
                http_api("GET", "/redir")
            with mock.patch.object(killswitch, "MAX_HTTP_RESPONSE_BYTES", 32):
                with self.assertRaises(killswitch.KillSwitchError):
                    http_api("GET", "/huge")
            import workspace_paths

            with self.assertRaises(workspace_paths.WorkspaceError) as wctx:
                http_api("GET", "/missing")
            self.assertEqual(wctx.exception.status, 404)
        finally:
            server.shutdown()
            server.server_close()

        # P0-7 & P1-11: --via-broker surfaces broker_reported=False as error and CLI exits non-zero.
        with tempfile.TemporaryDirectory() as tmp:
            sf = Path(tmp) / "dial.json"
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"KUBEAGENTS_AUTONOMY_ADMINS": "operator", "KUBEAGENTS_KILLSWITCH_BROKER_VERB": "revoke-auto-marks"}),
                mock.patch.object(autonomy, "_report_to_broker", return_value=False),
                mock.patch("vcs_client.call", return_value={"proposals_scanned": 0, "labels_removed": [], "statuses_reset": [], "errors": []}) as vcs_spy,
                redirect_stdout(buf),
            ):
                rc = cli.main(["killswitch", "--repo", "acme/r", "--via-broker", "--execute", "--state-file", str(sf)])
            self.assertEqual(rc, contract.EXIT_FAIL)
            vcs_spy.assert_called_once()
            self.assertEqual(vcs_spy.call_args.args[0], "revoke-auto-marks")
            payload = json.loads(buf.getvalue())
            self.assertIs(payload["autonomy"]["broker_reported"], False)
            self.assertTrue(payload["errors"])

            # Truncated output also exits non-zero.
            buf2 = io.StringIO()
            with (
                mock.patch("vcs_client.call", return_value={"proposals_scanned": 100, "labels_removed": [], "statuses_reset": [], "errors": [], "truncated": True}),
                redirect_stdout(buf2),
            ):
                rc2 = cli.main(["killswitch", "--repo", "acme/r", "--via-broker", "--state-file", str(sf)])
            self.assertEqual(rc2, contract.EXIT_FAIL)


if __name__ == "__main__":
    unittest.main()
