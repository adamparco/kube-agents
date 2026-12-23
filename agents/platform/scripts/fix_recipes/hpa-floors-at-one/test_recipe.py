#!/usr/bin/env python3
"""Tests for the `hpa-floors-at-one` declarative edit-manifest recipe."""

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

PATH = "clusters/dev/shop/api-hpa.yaml"
BASE = (
    "apiVersion: autoscaling/v2\n"
    "kind: HorizontalPodAutoscaler\n"
    "metadata:\n"
    "  name: api-hpa\n"
    "  namespace: shop\n"
    "spec:\n"
    "  scaleTargetRef:\n"
    "    apiVersion: apps/v1\n"
    "    kind: Deployment\n"
    "    name: api\n"
    "  minReplicas: 1\n"
    "  maxReplicas: 10\n"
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


class HpaFloorsAtOneTest(unittest.TestCase):
    def test_registry_and_valid_edit(self) -> None:
        recipe = registry.recipe(fix.KIND)
        self.assertIsNotNone(recipe)
        self.assertEqual(recipe.health, "none")
        self.assertEqual(recipe.applied, "")
        built = fix.generate({"manifest": BASE, "edits": {"spec.minReplicas": 2}}, "f-1")
        self.assertIsNotNone(built)
        name, head = built
        self.assertEqual(name, "api-hpa")
        verified = automerge_edit.verify_edited_manifest(recipe, fix, _git_diff(BASE, head), PATH, BASE, head)
        self.assertEqual(verified.kind, fix.KIND)

    def test_rejects_invalid_and_undeclared(self) -> None:
        recipe = registry.recipe(fix.KIND)
        self.assertFalse(fix.allowed_edit(("spec", "minReplicas"), 1, 10))
        self.assertFalse(fix.allowed_edit(("spec", "minReplicas"), 2, 1))
        self.assertFalse(fix.allowed_edit(("spec", "maxReplicas"), 10, 20))
        bad_head = BASE.replace("maxReplicas: 10", "maxReplicas: 20")
        with self.assertRaises(automerge_edit.EditRefused):
            automerge_edit.verify_edited_manifest(recipe, fix, _git_diff(BASE, bad_head), PATH, BASE, bad_head)

    def test_live_checks(self) -> None:
        change = SimpleNamespace(name="api-hpa", namespace="shop", values={"spec.minReplicas": 2})
        hpa = {"kind": "HorizontalPodAutoscaler", "metadata": {"name": "api-hpa", "namespace": "shop"}, "spec": {"maxReplicas": 5, "scaleTargetRef": {"kind": "Deployment", "name": "api"}}}
        dep = {"kind": "Deployment", "metadata": {"name": "api", "namespace": "shop", "generation": 1}, "spec": {"replicas": 2}, "status": {"observedGeneration": 1, "readyReplicas": 2}}
        self.assertTrue(all(r["passed"] for r in checks.checks(change, {"items": [hpa, dep]})))
        hpa_small = {**hpa, "spec": {**hpa["spec"], "maxReplicas": 1}}
        self.assertFalse(all(r["passed"] for r in checks.checks(change, {"items": [hpa_small, dep]})))


if __name__ == "__main__":
    unittest.main()
