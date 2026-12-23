#!/usr/bin/env python3
"""Tests for the `blocking-pdb` declarative edit-manifest recipe."""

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

PATH = "clusters/dev/shop/api-pdb.yaml"
BASE = (
    "apiVersion: policy/v1\n"
    "kind: PodDisruptionBudget\n"
    "metadata:\n"
    "  name: api-pdb\n"
    "  namespace: shop\n"
    "spec:\n"
    "  maxUnavailable: 0\n"
    "  selector:\n"
    "    matchLabels:\n"
    "      app: api\n"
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


class BlockingPdbTest(unittest.TestCase):
    def test_registry_and_valid_edit(self) -> None:
        recipe = registry.recipe(fix.KIND)
        self.assertIsNotNone(recipe)
        built = fix.generate({"manifest": BASE, "edits": {"spec.maxUnavailable": 1}}, "f-1")
        self.assertIsNotNone(built)
        name, head = built
        self.assertEqual(name, "api-pdb")
        verified = automerge_edit.verify_edited_manifest(recipe, fix, _git_diff(BASE, head), PATH, BASE, head)
        self.assertEqual(verified.kind, fix.KIND)
        self.assertTrue(fix.allowed_edit(("spec", "minAvailable"), 3, 2))
        self.assertTrue(fix.allowed_edit(("spec", "minAvailable"), "100%", "50%"))

    def test_rejects_invalid_and_unsafe_yaml(self) -> None:
        recipe = registry.recipe(fix.KIND)
        self.assertFalse(fix.allowed_edit(("spec", "minAvailable"), 2, 3))
        self.assertFalse(fix.allowed_edit(("spec", "minAvailable"), 2, 0))
        self.assertFalse(fix.allowed_edit(("spec", "maxUnavailable"), 1, 2))
        self.assertFalse(fix.allowed_edit(("spec", "maxUnavailable"), 0, 5))
        head_bad = BASE.replace("maxUnavailable: 0", "maxUnavailable: 5")
        with self.assertRaises(automerge_edit.EditRefused):
            automerge_edit.verify_edited_manifest(recipe, fix, _git_diff(BASE, head_bad), PATH, BASE, head_bad)
        tmpl_base = BASE + "# {{ .Release.Name }}\n"
        with self.assertRaises(automerge_edit.EditRefused):
            automerge_edit.verify_edited_manifest(
                recipe, fix, _git_diff(tmpl_base, tmpl_base.replace("0", "1")), PATH, tmpl_base, tmpl_base.replace("0", "1")
            )

    def test_live_checks(self) -> None:
        change = SimpleNamespace(name="api-pdb", namespace="shop", values={"spec.maxUnavailable": 1})
        pdb = {"kind": "PodDisruptionBudget", "metadata": {"name": "api-pdb", "namespace": "shop"}, "spec": {"selector": {"matchLabels": {"app": "api"}}}}
        dep = {"kind": "Deployment", "metadata": {"name": "api", "namespace": "shop", "generation": 1}, "spec": {"replicas": 3, "template": {"metadata": {"labels": {"app": "api"}}}}, "status": {"observedGeneration": 1, "readyReplicas": 3}}
        self.assertTrue(all(r["passed"] for r in checks.checks(change, {"items": [pdb, dep]})))
        self.assertEqual(checks.checks(change, {"items": []})[0]["status"], "unknown")

        # minAvailable 99% at replicas=2 requires ceil(1.98)=2 pods, blocking all evictions.
        dep2 = {**dep, "spec": {**dep["spec"], "replicas": 2}}
        pct_block = SimpleNamespace(name="api-pdb", namespace="shop", values={"spec.minAvailable": "99%"})
        res_block = {r["name"]: r for r in checks.checks(pct_block, {"items": [pdb, dep2]})}
        self.assertFalse(res_block[checks.CHECK_ALLOWS]["passed"])
        pct_ok = SimpleNamespace(name="api-pdb", namespace="shop", values={"spec.minAvailable": "50%"})
        res_ok = {r["name"]: r for r in checks.checks(pct_ok, {"items": [pdb, dep2]})}
        self.assertTrue(res_ok[checks.CHECK_ALLOWS]["passed"])
        # Dual-field PDB with maxUnavailable=1 and minAvailable=100% must fail.
        dual = SimpleNamespace(
            name="api-pdb", namespace="shop", values={"spec.maxUnavailable": 1, "spec.minAvailable": "100%"}
        )
        res_dual = {r["name"]: r for r in checks.checks(dual, {"items": [pdb, dep]})}
        self.assertFalse(res_dual[checks.CHECK_ALLOWS]["passed"])

        # Recipe declares health: none (PDB is not a workload) and no fixed applied_value probe.
        recipe = registry.recipe(fix.KIND)
        self.assertEqual(recipe.health, "none")
        self.assertEqual(recipe.applied, "")


if __name__ == "__main__":
    unittest.main()
