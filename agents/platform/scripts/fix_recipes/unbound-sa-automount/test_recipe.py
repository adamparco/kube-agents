#!/usr/bin/env python3
"""Tests for the `unbound-sa-automount` declarative edit-manifest recipe."""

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

PATH = "clusters/dev/shop/worker-sa.yaml"
BASE = (
    "apiVersion: v1\n"
    "kind: ServiceAccount\n"
    "metadata:\n"
    "  name: worker\n"
    "  namespace: shop\n"
    "automountServiceAccountToken: true\n"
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


class UnboundSaAutomountTest(unittest.TestCase):
    def test_registry_and_valid_edit(self) -> None:
        recipe = registry.recipe(fix.KIND)
        self.assertIsNotNone(recipe)
        self.assertEqual(recipe.verify, "edit-manifest")
        built = fix.generate({"manifest": BASE, "edits": {"automountServiceAccountToken": False}}, "f-1")
        self.assertIsNotNone(built)
        name, head = built
        self.assertEqual(name, "worker")
        self.assertIsNone(fix.read_inputs(head))
        verified = automerge_edit.verify_edited_manifest(recipe, fix, _git_diff(BASE, head), PATH, BASE, head)
        self.assertEqual(verified.kind, fix.KIND)

    def test_rejects_reenable_template_anchor_and_undeclared(self) -> None:
        recipe = registry.recipe(fix.KIND)
        self.assertFalse(fix.allowed_edit(("automountServiceAccountToken",), False, True))
        self.assertFalse(fix.allowed_edit(("automountServiceAccountToken",), True, "false"))
        self.assertFalse(fix.allowed_edit(("otherField",), True, False))
        for bad_base in (
            BASE + "# {{ .Values.x }}\n",
            BASE.replace("worker", "&w worker"),
        ):
            bad_head = bad_base.replace("true", "false")
            with self.assertRaises(automerge_edit.EditRefused):
                automerge_edit.verify_edited_manifest(recipe, fix, _git_diff(bad_base, bad_head), PATH, bad_base, bad_head)

    def test_live_checks(self) -> None:
        change = SimpleNamespace(name="worker", namespace="shop", object="ServiceAccount/worker")
        sa = {"kind": "ServiceAccount", "metadata": {"name": "worker", "namespace": "shop"}, "automountServiceAccountToken": True}
        self.assertTrue(all(r["passed"] for r in checks.checks(change, {"items": [sa]})))
        rb = {"kind": "RoleBinding", "metadata": {"name": "r", "namespace": "shop"}, "subjects": [{"kind": "ServiceAccount", "name": "worker"}]}
        self.assertFalse(all(r["passed"] for r in checks.checks(change, {"items": [sa, rb]})))
        self.assertEqual([r["status"] for r in checks.checks(change, {"items": []})], ["unknown"] * len(checks.CHECK_NAMES))


if __name__ == "__main__":
    unittest.main()
