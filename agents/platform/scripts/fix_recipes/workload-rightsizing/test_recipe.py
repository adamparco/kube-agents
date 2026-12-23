#!/usr/bin/env python3
"""Tests for the `workload-rightsizing` declarative edit-manifest recipe."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import automerge_edit  # noqa: E402
import checks  # noqa: E402
import fix  # noqa: E402
from fix_recipes import registry  # noqa: E402

PATH = "clusters/dev/shop/api-deploy.yaml"
BASE = (
    "apiVersion: apps/v1\n"
    "kind: Deployment\n"
    "metadata:\n"
    "  name: api\n"
    "  namespace: shop\n"
    "spec:\n"
    "  replicas: 2\n"
    "  template:\n"
    "    spec:\n"
    "      containers:\n"
    "        - name: api\n"
    "          image: example.com/api:1.0\n"
    "          resources:\n"
    "            requests:\n"
    "              cpu: 500m\n"
    "              memory: 1Gi\n"
    "            limits:\n"
    "              cpu: 1000m\n"
    "              memory: 2Gi\n"
)


def _git_diff(base: str, head: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        target = root / PATH
        target.parent.mkdir(parents=True)
        target.write_text(base, encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "add", PATH], cwd=root, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "base"],
            cwd=root,
            check=True,
        )
        target.write_text(head, encoding="utf-8")
        return subprocess.run(["git", "diff", "--no-color"], cwd=root, check=True, capture_output=True, text=True).stdout


class WorkloadRightsizingTest(unittest.TestCase):
    def test_registry_and_valid_edit(self) -> None:
        recipe = registry.recipe(fix.KIND)
        self.assertIsNotNone(recipe)
        built = fix.generate(
            {"manifest": BASE, "edits": {fix.REQ_CPU_PATH: "250m", fix.REQ_MEM_PATH: "512Mi"}},
            "f-1",
        )
        self.assertIsNotNone(built)
        name, head = built
        self.assertEqual(name, "api")
        verified = automerge_edit.verify_edited_manifest(recipe, fix, _git_diff(BASE, head), PATH, BASE, head)
        self.assertEqual(verified.kind, fix.KIND)

    def test_rejects_extreme_ratio_and_undeclared(self) -> None:
        recipe = registry.recipe(fix.KIND)
        self.assertFalse(fix.allowed_edit(("spec", "template", "spec", "containers", 0, "resources", "requests", "cpu"), "500m", "10m"))
        self.assertFalse(fix.allowed_edit(("spec", "template", "spec", "containers", 0, "resources", "requests", "memory"), "1Gi", "1Mi"))
        self.assertFalse(fix.allowed_edit(("spec", "template", "spec", "containers", 0, "image"), "a", "b"))
        bad_head = BASE.replace("example.com/api:1.0", "example.com/api:2.0")
        with self.assertRaises(automerge_edit.EditRefused):
            automerge_edit.verify_edited_manifest(recipe, fix, _git_diff(BASE, bad_head), PATH, BASE, bad_head)

    def test_guards_container_target_and_requests_vs_limits(self) -> None:
        sidecar_first = (
            "apiVersion: apps/v1\n"
            "kind: Deployment\n"
            "metadata:\n"
            "  name: api\n"
            "  namespace: shop\n"
            "spec:\n"
            "  replicas: 2\n"
            "  template:\n"
            "    spec:\n"
            "      containers:\n"
            "        - name: istio-proxy\n"
            "          image: example.com/proxy:1.0\n"
            "          resources:\n"
            "            requests:\n"
            "              cpu: 500m\n"
            "              memory: 1Gi\n"
            "        - name: api\n"
            "          image: example.com/api:1.0\n"
        )
        # Named container mismatch refuses to edit containers[0].
        self.assertIsNone(
            fix.generate({"manifest": sidecar_first, "container": "api", "edits": {fix.REQ_CPU_PATH: "250m"}}, "f-1")
        )
        # Multi-container pod without explicit container name refuses guessing containers[0].
        self.assertIsNone(
            fix.generate({"manifest": sidecar_first, "edits": {fix.REQ_CPU_PATH: "250m"}}, "f-1")
        )
        # Explicit match on containers[0] is permitted.
        self.assertIsNotNone(
            fix.generate({"manifest": sidecar_first, "container": "istio-proxy", "edits": {fix.REQ_CPU_PATH: "250m"}}, "f-1")
        )
        # Requests exceeding limits on single-container pod is refused.
        self.assertIsNone(
            fix.generate({"manifest": BASE, "container": "api", "edits": {fix.REQ_CPU_PATH: "2000m"}}, "f-1")
        )
        self.assertIsNone(
            fix.generate({"manifest": BASE, "container": "api", "edits": {fix.LIM_MEM_PATH: "512Mi"}}, "f-1")
        )
        # Explicit doc_index pointing at wrong kind is refused.
        pod_yaml = BASE.replace("apiVersion: apps/v1", "apiVersion: v1").replace("kind: Deployment", "kind: Pod")
        self.assertIsNone(
            fix.generate({"manifest": pod_yaml, "doc_index": 0, "container": "api", "edits": {fix.REQ_CPU_PATH: "250m"}}, "f-1")
        )

    def test_live_checks(self) -> None:
        change = SimpleNamespace(name="api", namespace="shop")
        dep = {"kind": "Deployment", "metadata": {"name": "api", "namespace": "shop", "generation": 2}, "spec": {"replicas": 2}, "status": {"observedGeneration": 2, "readyReplicas": 2}}
        self.assertTrue(all(r["passed"] for r in checks.checks(change, {"items": [dep]})))
        unready = {**dep, "status": {"observedGeneration": 2, "readyReplicas": 1}}
        self.assertFalse(all(r["passed"] for r in checks.checks(change, {"items": [unready]})))


if __name__ == "__main__":
    unittest.main()
