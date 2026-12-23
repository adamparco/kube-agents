#!/usr/bin/env python3
"""Tests for the `fsgroup-on-root-mismatch` declarative edit-manifest recipe."""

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
    "      securityContext:\n"
    "        fsGroupChangePolicy: Always\n"
    "        fsGroup: 0\n"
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


class FsgroupOnRootMismatchTest(unittest.TestCase):
    def test_registry_and_valid_edits(self) -> None:
        recipe = registry.recipe(fix.KIND)
        self.assertIsNotNone(recipe)
        self.assertEqual(recipe.health, "restart_flat")
        self.assertEqual(recipe.applied, "")
        built = fix.generate(
            {
                "manifest": BASE,
                "edits": {
                    fix.POLICY_PATH: "OnRootMismatch",
                    fix.GID_PATH: 1000,
                },
            },
            "f-1",
        )
        self.assertIsNotNone(built)
        name, head = built
        self.assertEqual(name, "api")
        verified = automerge_edit.verify_edited_manifest(recipe, fix, _git_diff(BASE, head), PATH, BASE, head)
        self.assertEqual(verified.kind, fix.KIND)

    def test_rejects_downgrade_root_and_anchor(self) -> None:
        recipe = registry.recipe(fix.KIND)
        self.assertFalse(fix.allowed_edit(fix.POLICY_PATH.split("."), "OnRootMismatch", "Always"))
        self.assertFalse(fix.allowed_edit(fix.GID_PATH.split("."), 1000, 0))
        self.assertFalse(fix.allowed_edit(("spec", "replicas"), 2, 5))
        anchor_base = BASE.replace("Always", "&p Always")
        with self.assertRaises(automerge_edit.EditRefused):
            automerge_edit.verify_edited_manifest(
                recipe, fix, _git_diff(anchor_base, anchor_base.replace("0", "1000")), PATH, anchor_base, anchor_base.replace("0", "1000")
            )

    def test_live_checks(self) -> None:
        change = SimpleNamespace(name="api", namespace="shop")
        dep = {"kind": "Deployment", "metadata": {"name": "api", "namespace": "shop", "generation": 1}, "spec": {"replicas": 2}, "status": {"observedGeneration": 1, "readyReplicas": 2}}
        self.assertTrue(all(r["passed"] for r in checks.checks(change, {"items": [dep]})))
        self.assertEqual(checks.checks(change, {"items": []})[0]["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
