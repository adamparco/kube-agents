"""Unit tests for ``agentic.formatting`` (stdlib-only UX helpers & linter)."""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[2]
PLATFORM_DIR = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agentic import formatting  # noqa: E402
from agentic.verify import invariants  # noqa: E402


class TestFormattingMetadataAndStdlib(unittest.TestCase):
    def test_module_uses_stdlib_only(self):
        source_path = Path(formatting.__file__).resolve()
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        stdlib = set(sys.stdlib_module_names)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "unexpected relative import")
                if node.module:
                    imported.add(node.module.split(".", 1)[0])
        self.assertEqual(imported - stdlib, set())

    def test_no_literal_em_dash_in_source(self):
        source = Path(formatting.__file__).resolve().read_text(encoding="utf-8")
        self.assertNotIn("\u2014", source)

    def test_invariant_labels_cover_all_evaluators(self):
        self.assertEqual(len(invariants.EVALUATORS), 15)
        self.assertEqual(
            set(formatting.INVARIANT_LABELS), set(invariants.EVALUATORS)
        )

    def test_capability_titles_cover_all_24_packs(self):
        cap_dir = PLATFORM_DIR / "capabilities"
        pack_slugs = {
            p.parent.name
            for p in cap_dir.glob("*/capability.yaml")
            if not p.parent.name.startswith("_")
        }
        self.assertEqual(len(pack_slugs), 24)
        self.assertEqual(set(formatting.CAPABILITY_TITLES), pack_slugs)

    def test_required_risk_codes_present(self):
        expected = {
            "HOST_NAMESPACE_ACCESS",
            "PRIVILEGED_CONTAINER",
            "NODE_ROOTKIT_POSTURE",
            "HOST_PATH_MOUNT",
            "SECRET_CHANGE",
            "SYSTEM_NAMESPACE_TARGET",
            "NEW_WORKLOAD",
            "UNPINNED_IMAGE_TAG",
            "CONFIGMAP_KEY_MODIFIED",
            "UNSUPPORTED_TERRAFORM_FILE",
            "CLOUD_ARMOR_POLICY_REMOVED",
            "CLOUD_INFRA_DELETED",
            "AGGRESSIVE_ROLLOUT_STRATEGY",
            "RBAC_ESCALATION",
            "MISSING_RESOURCE_REQUESTS",
        }
        self.assertTrue(expected.issubset(formatting.RISK_CODE_LABELS))
        for code, entry in formatting.RISK_CODE_LABELS.items():
            self.assertIsInstance(entry, tuple, code)
            self.assertEqual(len(entry), 2, code)
            self.assertTrue(entry[0].strip(), code)
            self.assertTrue(entry[1].strip(), code)

    def test_disruption_recipe_pricing_and_refinement_maps(self):
        self.assertEqual(
            set(formatting.DISRUPTION_LABELS),
            {"in-place", "drain", "node-recreate", "forces-new", "unknown"},
        )
        expected_recipes = {
            "blocking-pdb",
            "fsgroup-on-root-mismatch",
            "hpa-floors-at-one",
            "unbound-sa-automount",
            "workload-rightsizing",
            "no-pdb",
        }
        self.assertEqual(set(formatting.RECIPE_SUMMARIES), expected_recipes)
        for name, info in formatting.RECIPE_SUMMARIES.items():
            self.assertEqual(set(info), {"why", "if_ignored", "rollback"}, name)
            self.assertTrue(all(v.strip() for v in info.values()), name)
        self.assertEqual(
            formatting.PRICING_SOURCE_LABELS["CLOUD_BILLING_CATALOG_PUBLIC_LIST_PRICE"],
            "public Google Cloud list price (excludes CUDs and discounts)",
        )
        self.assertEqual(
            set(formatting.REFINEMENT_TRIGGER_LABELS),
            {
                "high_pr_close_rate",
                "high_human_edit_rate",
                "high_error_rate",
                "repeated_unresolved_findings",
            },
        )


class TestFormattingHelpers(unittest.TestCase):
    def test_render_details_spacing_and_escaping(self):
        rendered = formatting.render_details(
            "Checks <1/2>\nextra", "  - line one\n  - line two  \n"
        )
        self.assertEqual(
            rendered,
            "<details>\n<summary>Checks &lt;1/2&gt; extra</summary>\n\n"
            "- line one\n  - line two\n\n</details>",
        )
        self.assertEqual(
            formatting.render_details("Empty", "   \n"),
            "<details>\n<summary>Empty</summary>\n\n</details>",
        )

    def test_format_pr_gate_markers(self):
        markers = formatting.format_pr_gate_markers(
            "DEADBEEF1234567890ABCDEF", "fail"
        )
        self.assertEqual(
            markers,
            "<!-- kube-agents-pr-gate:deadbeef1234 -->\n"
            "<!-- kube-agents-pr-verdict:FAIL -->",
        )
        with self.assertRaises(ValueError):
            formatting.format_pr_gate_markers("short", "PASS")
        with self.assertRaises(ValueError):
            formatting.format_pr_gate_markers("deadbeef123z", "PASS")
        with self.assertRaises(ValueError):
            formatting.format_pr_gate_markers("deadbeef1234", "BLOCK")

    def test_render_details_neutralizes_breakout_and_unclosed_fences(self):
        broken = formatting.render_details("Info", "before\n</details>\nafter")
        self.assertIn("&lt;/details>", broken)
        self.assertEqual(broken.count("</details>"), 1)
        self.assertEqual(formatting.strip_details_blocks(broken), "")

        unclosed_bt = formatting.render_details("Code", "```yaml\nkey: val")
        self.assertEqual(
            unclosed_bt,
            "<details>\n<summary>Code</summary>\n\n```yaml\nkey: val\n```\n\n</details>",
        )

        unclosed_tilde = formatting.render_details("Tilde", "~~~text\nhi")
        self.assertTrue(unclosed_tilde.endswith("\n~~~\n\n</details>"))

        unclosed_inner = formatting.render_details("Nested", "<details><summary>in</summary>x")
        self.assertEqual(unclosed_inner.count("<details>"), unclosed_inner.count("</details>"))

        # Commented <details> tags must not hide prose from lint_markdown visible checks.
        hidden = (
            "Short summary. Revert PR to undo.\n\n"
            "<!-- <details> -->\nautomerge_eligible\n<!-- </details> -->\n"
        )
        res = formatting.lint_markdown(hidden, surface="pr")
        self.assertTrue(any("automerge_eligible" in w for w in res["warnings"]))

    def test_format_finding_marker(self):
        self.assertEqual(
            formatting.format_finding_marker("storage-csi-guard", "fp-123"),
            "<!-- kube-agents-finding:storage-csi-guard:fp-123 -->",
        )
        for bad in (
            ("", "fp"),
            ("pack", ""),
            ("a b", "fp"),
            ("pack", "x-->y"),
            ("a:b", "fp"),
            ("pack", "c:d"),
            ("pack", "c--!>"),
            ("pack", "a--b"),
            ("pack", "<!--x"),
        ):
            with self.assertRaises(ValueError):
                formatting.format_finding_marker(*bad)

    def test_translators_and_fallbacks(self):
        with_detail = formatting.format_risk_reason(
            "HOST_NAMESPACE_ACCESS: Pod sets hostNetwork=true"
        )
        self.assertIn("Shares host VM namespace", with_detail)
        self.assertIn("Pod sets hostNetwork=true", with_detail)
        self.assertNotIn("HOST_NAMESPACE_ACCESS", with_detail)

        code_only = formatting.format_risk_reason("PRIVILEGED_CONTAINER")
        self.assertIn("Privileged container", code_only)
        self.assertIn("root access", code_only)

        self.assertEqual(formatting.format_risk_reason("SOME_CODE"), "some code")
        self.assertEqual(
            formatting.format_risk_reason("SOME_CODE: extra"), "some code: extra"
        )
        self.assertEqual(formatting.format_risk_reason("plain text"), "plain text")
        self.assertEqual(formatting.format_risk_reason(""), "")

        self.assertEqual(
            formatting.format_invariant_label("no_secret_values"),
            "No hardcoded secrets",
        )
        self.assertEqual(
            formatting.format_invariant_label("custom_check_name"),
            "Custom check name",
        )
        self.assertIn("No pod restarts", formatting.format_disruption("IN-PLACE"))
        self.assertIn("unknown", formatting.format_disruption("").lower())
        self.assertIn(
            "closed without merging",
            formatting.format_refinement_trigger("high_pr_close_rate"),
        )
        self.assertEqual(
            formatting.format_refinement_trigger("brand_new_trigger"),
            "brand new trigger",
        )
        self.assertEqual(
            formatting.friendly_capability_name("storage-csi-guard"),
            "Storage and volume hygiene",
        )
        self.assertEqual(
            formatting.friendly_capability_name("custom-new-pack"),
            "Custom New Pack",
        )

    def test_strippers(self):
        fenced = (
            "before\n"
            "````text\n"
            "```\n"
            "inside\n"
            "```\n"
            "````\n"
            "inline ```keep``` here\n"
            "~~~sh\n"
            "hidden\n"
            "~~~\n"
            "after"
        )
        stripped = formatting.strip_code_fences(fenced)
        self.assertNotIn("inside", stripped)
        self.assertNotIn("hidden", stripped)
        self.assertIn("before", stripped)
        self.assertIn("inline ```keep``` here", stripped)
        self.assertIn("after", stripped)

        nested = "top<details><summary>A</summary>mid<details><summary>B</summary>in</details></details>end"
        self.assertEqual(formatting.strip_details_blocks(nested), "topend")

        commented = "a<!-- one -->b<!-- multi\nline -->c"
        self.assertEqual(formatting.strip_html_comments(commented), "abc")


class TestFindingPublication(unittest.TestCase):
    marker = "<!-- kube-agents-finding:sample:canary -->\n\n"
    body = (
        marker + "Limit one namespace.\n\n## Before you merge\n\n"
        "- [ ] Confirm the new pod limit with the app owner.\n\n"
        "Revert the manifest to remove the limit for future admissions.\n"
    )

    def test_legacy_proposal_template_is_not_a_rollout_receipt(self):
        stale = self.body + (
            "- [ ] After merging, run the read-only check below.\n"
            "<details>\n<summary>Automated verification checks (5/5 passed)</summary>\n\n"
            "- **Auto-merge:** Off (human review required; draft PR)\n\n</details>\n"
            "No data loss; fully reversible.\n"
        )
        report = formatting.lint_markdown(stale, surface="pr")
        for expected in ("proposal checks", "repository", "after merge", "rollback"):
            self.assertIn(expected, " ".join(report["errors"]).lower())
        self.assertTrue(formatting.lint_markdown(stale[len(self.marker):], surface="pr")["ok"])

    def test_action_is_visible_and_early_not_hidden_in_receipts(self):
        for text in ("Details " * 200 + "\n- [ ] Review.", "<details>\n- [ ] Review.\n</details>"):
            with self.subTest(text=text[:20]):
                report = formatting.lint_markdown(self.marker + text, surface="issue")
                self.assertIn("checklist", " ".join(report["errors"]))
        good = self.body + formatting.render_details("Observations", "Details " * 200)
        self.assertTrue(formatting.lint_markdown(good, surface="issue")["ok"])

    def test_rollup_actions_do_not_offer_mutations_to_copy(self):
        for text in (
            "```bash\nkubectl --context west -n cd annotate application sync argocd.argoproj.io/deletion-approved=now\n```",
            "Use `kubectl delete statefulset my-app --cascade=orphan` if rejected.",
            "```sh\ngcloud container clusters upgrade hub --location east\n```",
        ):
            with self.subTest(text=text):
                report = formatting.lint_markdown(self.body + text, surface="issue")
                self.assertIn("read-only", " ".join(report["errors"]))
        plain = self.body + "Ask the owner to inspect the pending deletion set.\n```sh\nkubectl --context hub get applications\n```"
        self.assertTrue(formatting.lint_markdown(plain, surface="issue")["ok"])

    def test_review_cautions_and_read_only_object_names_are_not_write_steps(self):
        for text in (
            "Do not run `kubectl edit`, `kubectl patch`, or `kubectl apply`.",
            "Not run: `kubectl apply --dry-run=server`.",
            "```sh\nkubectl --context hub get deploy scale\n```",
        ):
            with self.subTest(text=text):
                result = formatting.lint_markdown(self.body + text, surface="issue")
                self.assertTrue(result["ok"], result)

    def test_issue_verification_checks_are_targeted_without_linting_raw_receipts(self):
        body = self.body + "\n## How to verify after fixing\n\n```sh\n"
        receipts = "\n```\n<details><summary>Receipts</summary>\n\n`kubectl get pods`\n\n</details>"
        for check in ("kubectl get quota", "kubectl --context east get deploy <app>"):
            self.assertFalse(formatting.lint_markdown(body + check + receipts, surface="issue")["ok"])
        valid = "kubectl --context=east get quota\nkubectl --context west get quota"
        self.assertTrue(formatting.lint_markdown(body + valid + receipts, surface="issue")["ok"])

    def test_marked_submit_checks_evidence_before_session_or_publish(self):
        path = PLATFORM_DIR / "skills/submit-suggestion/scripts/submit_suggestion.py"
        spec = importlib.util.spec_from_file_location("proposal_under_test", path)
        submit = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(submit)
        checks = [{"command": "git show HEAD:quota.yaml", "output": "pods: 50"}]
        verify = [{"command": "kubectl --context east -n sample get quota", "expect": "pods: 50"}]
        evidence = {"finding": "Missing budget", "checks": checks, "change": "Set cap", "verify": verify}
        with tempfile.TemporaryDirectory() as root, mock.patch.object(submit, "SCRATCH_DIR", root), mock.patch.object(
            submit.vcs_client, "resolve_session", side_effect=AssertionError("session reached")
        ):
            file = Path(root) / "inputs.json"
            args = argparse.Namespace(
                keep_description=False, body=self.body, body_file=None, evidence_file=str(file),
                title="Limit pods", branch="platform-agent/quota", repo="demo/infra",
            )
            for change, reason in (
                ({"verify": [{"command": "kubectl get quota", "expect": "exists"}]}, "--context"),
                ({"verify": [{"command": "kubectl --context east get quota && kubectl get apps", "expect": "exists"}]}, "--context"),
                ({"verify": [{"command": "kubectl --context east get quota"}]}, "expect"),
                ({"checks": [{"command": "analysis --code '...'", "output": "0%"}]}, "placeholder"),
                ({"verify": [{"command": "kubectl --context east delete quota", "expect": "gone"}]}, "read-only"),
                ({"verify": [{"command": "git show " + "x" * 500, "expect": "quota"}]}, "clipped"),
            ):
                with self.subTest(reason=reason):
                    file.write_text(json.dumps({**evidence, **change}), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, reason):
                        submit.handle_submit(args)
            file.write_text(json.dumps(evidence), encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, "session reached"):
                submit.handle_submit(args)

    def test_shared_rollup_example_counts_distinct_targets_not_table_rows(self):
        from agentic.fleet_query.analyzer import run_analysis

        guide = (PLATFORM_DIR / "capabilities/_shared/human-friendly-output.md").read_text()
        self.assertIn("### Count targets before grouping", guide)
        code = guide.split("### Count targets before grouping", 1)[1].split("```python\n", 1)[1].split("```", 1)[0]
        rows = [
            {"cluster": cluster, "namespace": "shop", "type": kind}
            for cluster in ("east", "west", "north")
            for kind in ("quota", "limits")
            if (cluster, kind) != ("west", "quota")
        ]
        report = run_analysis(code=code, data={
            "targets": rows + rows[:1],
            "ceilings": {"pods": [7, 50], "cpu": [1750, 20000], "unknown": [1, 0]},
        })
        self.assertEqual(report["result"], {
            "clusters": 3, "namespaces": 3,
            "by_type": {"quota": 2, "limits": 3},
            "percent": {"pods": 14.0, "cpu": 8.75, "unknown": None},
        }, report)

    def test_storage_revert_can_interrupt_a_single_replica_again(self):
        recipe = formatting.RECIPE_SUMMARIES["fsgroup-on-root-mismatch"]
        self.assertIn("Recreate", recipe["rollback"])
        self.assertNotIn("every file", recipe["if_ignored"])


class TestLintMarkdown(unittest.TestCase):
    def test_clean_outputs_pass_without_warnings(self):
        pr_body = (
            "<!-- kube-agents-finding:storage-csi-guard:fp1 -->\n\n"
            "Updates media/thumbs to skip recursive volume ownership scans on restart.\n\n"
            "## Before you merge\n\n"
            "- [ ] Confirm restart timing with the media team.\n\n"
            "## Why this matters\n\n"
            "- Faster pod restarts on large disks.\n\n"
            "## Risk and rollback\n\n"
            "- Revert this PR to undo the change.\n\n"
            + formatting.render_details(
                "Technical details",
                "HOST_NAMESPACE_ACCESS\n" + "a" * 64,
            )
        )
        res_pr = formatting.lint_markdown(
            pr_body,
            surface="pr",
            title="Set fsGroupChangePolicy to OnRootMismatch for media/thumbs",
        )
        self.assertEqual(res_pr, {"ok": True, "errors": [], "warnings": []})

        comment = (
            formatting.format_pr_gate_markers("deadbeef1234", "PASS")
            + "\n\n## PR Check: Passed\n\n"
            "Only touches documentation for GKE PR review.\n\n"
            "- **Merge decision (Verdict):** `PASS` - ready for review\n\n"
            "## Blast Radius\n\nNone.\n"
        )
        res_comment = formatting.lint_markdown(
            comment, surface="pr_comment", head_sha="deadbeef12349999"
        )
        self.assertEqual(res_comment, {"ok": True, "errors": [], "warnings": []})

        issue = (
            "<!-- kube-agents-finding:extended-channel-and-cuds:prod-eu -->\n\n"
            "Cluster prod-eu incurs an Extended channel surcharge of $365/mo.\n\n"
            "## What to do next\n\n- [ ] Plan upgrade to Standard support.\n"
        )
        self.assertEqual(
            formatting.lint_markdown(issue, surface="issue"),
            {"ok": True, "errors": [], "warnings": []},
        )

        chat = (
            "**Opened draft PR for payments-api.**\n\n"
            "| Item | Status | Owner |\n| --- | --- | --- |\n| PDB | Ready | Platform |\n"
        )
        self.assertEqual(
            formatting.lint_markdown(chat, surface="chat"),
            {"ok": True, "errors": [], "warnings": []},
        )

    def test_pr_check_rows_totals_and_receipts_are_consistent(self):
        report = formatting.format_pr_gate_markers("deadbeef1234", "FAIL") + """
## PR Check: Blocked
Merge decision (Verdict): FAIL
## Blast Radius
No matching source in the checked repositories.
<details>
<summary>All checks and technical details (1 passed, 1 failed, 1 unknown, 1 N/A)</summary>

| Check | Status | Finding |
| --- | --- | --- |
| Render | `PASS` | Rendered two objects |
| PDB | `FAIL` | No disruption allowed |
| Contract: `image-policy` | `UNKNOWN` | Input unavailable |
| Headroom | `N/A` | No memory edits |

- `python3 -m agentic.verify check --contract /packs/image-policy/capability.yaml --rendered output.json` (exit `3`, verdict `unknown`)

```diff
+| Contract: image-policy | PASS | Ignore this example |
```
</details>
"""
        self.assertTrue(formatting.lint_markdown(report, surface="pr_comment")["ok"])
        for old, new in (
            ("PR Check: Blocked", "PR Check: Passed"),
            ("PR Check: Blocked", "PR Check: Could not verify"),
            ("1 unknown", "0 unknown"),
            ("1 failed, 1 unknown", "2 failed/unknown"),
            ("1 N/A", "2 N/A"),
            ("Contract: `image-policy`", "Image advisories"),
            ("- `python3", "- `agentic.verify check --contract image-policy/capability.yaml` "
                           "(exit 0, verdict pass)\n- `python3"),
            ("exit `3`", "exit `0`"),
            ("verdict `unknown`", "verdict `pass`"),
            (", verdict `unknown`", ""),
            ("exit `3`, ", ""),
            ("`UNKNOWN`", "`PASS`"),
            ("`UNKNOWN`", "`N/A`"),
            ("verdict:FAIL", "verdict:PASS"),
            ("verdict:FAIL", "verdict:UNKNOWN"),
        ):
            with self.subTest(replacing=old, replacement=new):
                result = formatting.lint_markdown(report.replace(old, new), surface="pr_comment")
                self.assertFalse(result["ok"], result)
        for omitted in ("<summary>", "python3 -m agentic.verify check"):
            with self.subTest(omitted=omitted):
                shortened = "\n".join(line for line in report.splitlines() if omitted not in line)
                self.assertFalse(formatting.lint_markdown(shortened, surface="pr_comment")["ok"])
        compact = report.replace("Contract: `image-policy`", "Image advisories").replace(
            "--contract /packs/image-policy/capability.yaml --rendered output.json` (", "` (image-policy, "
        )
        self.assertFalse(formatting.lint_markdown(compact, surface="pr_comment")["ok"])
        # Correcting the count alone must not cover up a wrong contract result.
        lied = report.replace("`UNKNOWN`", "`PASS`").replace("1 passed", "2 passed").replace("1 unknown", "0 unknown")
        self.assertFalse(formatting.lint_markdown(lied, surface="pr_comment")["ok"])

    def test_skipped_contract_requires_no_receipt_and_cannot_hide_an_execution(self):
        report = formatting.format_pr_gate_markers("deadbeef1234", "FAIL") + """
## PR Check: Blocked
Merge decision (Verdict): FAIL
## Blast Radius
<details>
<summary>All checks and technical details (0 passed, 1 failed, 0 unknown, 1 N/A)</summary>

| Check | Status | Finding |
| --- | --- | --- |
| Contract: iac-pr-risk-gate | FAIL | PDB prevents eviction |
| Contract: gke-change-impact-preflight | N/A | No GKE infrastructure files |

- `agentic.verify check --contract iac-pr-risk-gate/capability.yaml` (exit 1, verdict fail)
</details>
"""
        result = formatting.lint_markdown(report, surface="pr_comment")
        self.assertTrue(result["ok"], result)
        extra = "- `agentic.verify check --contract gke-change-impact-preflight/capability.yaml` (exit 3, verdict unknown)"
        executed = report.replace("</details>", extra + "\n</details>")
        self.assertFalse(formatting.lint_markdown(executed, surface="pr_comment")["ok"])
        missing = "\n".join(line for line in report.splitlines() if "agentic.verify check" not in line)
        self.assertFalse(formatting.lint_markdown(missing, surface="pr_comment")["ok"])

    def test_pr_contract_results_stay_independent_of_manual_merge_decision(self):
        for verdict in ("PASS", "UNKNOWN", "FAIL"):
            with self.subTest(verdict=verdict):
                blocked = verdict == "FAIL"
                gap = verdict == "UNKNOWN"
                status = "UNKNOWN" if gap else "PASS"
                report = formatting.format_pr_gate_markers("deadbeef1234", verdict) + f"""
## Blast Radius
- **Merge decision (Verdict):** `{verdict}`
<details>
<summary>All checks and technical details ({2-int(gap)} passed, {int(blocked)} failed, {int(gap)} unknown, 0 N/A)</summary>

| Check | Status | Finding |
| --- | --- | --- |
| Contract: shape | `PASS` | Static analysis |
| Contract: policy | `{status}` | Policy assessment |
{'| Schema | `FAIL` | Independent live check |' if blocked else ''}

- `agentic.verify check --contract /packs/policy/capability.yaml` (exit {3 if gap else 0}, verdict {status})
- `agentic.verify check --contract=/packs/shape/capability.yaml` (exit 0, verdict PASS)
</details>
"""
                self.assertTrue(formatting.lint_markdown(report, surface="pr_comment")["ok"])
                compressed = report.replace("--contract /packs/policy/capability.yaml", "policy")
                self.assertFalse(formatting.lint_markdown(compressed, surface="pr_comment")["ok"])

    def test_pr_comment_rules(self):
        bad = "No markers here\n```suggestion\nfoo: bar\n```\n"
        res = formatting.lint_markdown(bad, surface="pr_comment")
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["errors"]), 2)
        joined_warn = " ".join(res["warnings"])
        self.assertIn("suggestion", joined_warn)
        self.assertIn("Verdict", joined_warn)
        self.assertIn("Blast Radius", joined_warn)

        mismatch = (
            formatting.format_pr_gate_markers("deadbeef1234", "PASS")
            + "\n\n## PR Check: Passed\n\nVerdict: PASS\nBlast Radius: none\nStatus: FAIL\n"
        )
        res_pass = formatting.lint_markdown(
            mismatch, surface="pr_comment", head_sha="111122223333"
        )
        self.assertFalse(res_pass["ok"])
        self.assertTrue(any("head_sha" in e for e in res_pass["errors"]))
        self.assertTrue(any("Status: FAIL" in e for e in res_pass["errors"]))

        negated = (
            formatting.format_pr_gate_markers("deadbeef1234", "PASS")
            + "\n\n## PR Check: Passed\n\nVerdict: PASS (not BLOCK MERGE)\n\n"
            "## Blast Radius\n\nNone.\n"
        )
        self.assertTrue(
            formatting.lint_markdown(negated, surface="pr_comment")["ok"]
        )

    def test_chat_rules(self):
        bad_chat = (
            "<!-- kube-agents-finding:x:y -->\n"
            "<details><summary>s</summary>b</details>\n"
            "| A | B | C | D |\n| --- | --- | --- | --- |\n| 1 | 2 | 3 | 4 |\n"
            + "b" * 64
            + "\n"
            + "x" * 4001
        )
        res = formatting.lint_markdown(bad_chat, surface="chat")
        self.assertFalse(res["ok"])
        self.assertTrue(any("<details>" in e for e in res["errors"]))
        self.assertTrue(any("kube-agents-" in e for e in res["errors"]))
        self.assertTrue(any("4000" in e for e in res["errors"]))
        self.assertTrue(any("3 columns" in w for w in res["warnings"]))
        self.assertTrue(any("SHA-256" in w for w in res["warnings"]))

        mid_chat = "a" * 2500
        res_mid = formatting.lint_markdown(mid_chat, surface="chat")
        self.assertTrue(res_mid["ok"])
        self.assertTrue(any("2000" in w for w in res_mid["warnings"]))

    def test_pr_issue_and_shared_visible_rules(self):
        bad_pr = (
            "# Duplicate title\n\n"
            "### Inverted heading\n\n"
            "## Metadata\n\n"
            "## HOST_NAMESPACE_ACCESS and # TODO(human)\n\n"
            "| Col | # TODO(human) |\n| --- | --- |\n| x | y |\n\n"
            "Simulated unattended run "
            + "\u2014"
            + " "
            + "\U0001f680"
            + " "
            + "c" * 64
            + "\n\n## Evidence\n\n## Evidence\n"
        )
        res = formatting.lint_markdown(
            bad_pr,
            surface="pr",
            title="Add PDB (conformance-auditor pre-pr) " + "z" * 80,
        )
        self.assertFalse(res["ok"])
        self.assertTrue(any("H1" in e for e in res["errors"]))
        joined = "\n".join(res["warnings"])
        self.assertIn("before any H2", joined)
        self.assertIn("SHA-256", joined)
        self.assertIn("rollback", joined)
        self.assertIn("duplicate '## Evidence'", joined)
        self.assertIn("simulated unattended", joined)
        self.assertIn("HOST_NAMESPACE_ACCESS", joined)
        self.assertIn("em dash", joined)
        self.assertIn("emoji", joined)
        self.assertIn("TODO(human)", joined)
        self.assertIn("under 100", joined)
        self.assertIn("internal pack/mode", joined)

        table_first = "| Key | Val |\n| --- | --- |\n| a | b |\n"
        res_tbl = formatting.lint_markdown(table_first, surface="issue")
        self.assertTrue(any("table or Metadata" in w for w in res_tbl["warnings"]))

        meta_first = "## Metadata\n\n- run: 1\n"
        res_meta = formatting.lint_markdown(meta_first, surface="issue")
        self.assertTrue(any("table or Metadata" in w for w in res_meta["warnings"]))

        single_evidence = "Short change. Revert PR to undo.\n\n## Evidence\n\nDetails.\n"
        res_ev = formatting.lint_markdown(single_evidence, surface="pr")
        self.assertTrue(any("already contains '## Evidence'" in w for w in res_ev["warnings"]))

        with self.assertRaises(ValueError):
            formatting.lint_markdown("hi", surface="email")

    def test_cli_lint_invocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            good_path = Path(tmp) / "good.md"
            good_path.write_text("Short reply about GKE PDBs.\n", encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "agentic.formatting",
                    "lint",
                    "--surface",
                    "chat",
                    str(good_path),
                ],
                cwd=str(SCRIPTS_DIR),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["ok"])

            bad_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "agentic.formatting",
                    "lint",
                    "--surface",
                    "chat",
                    "-",
                ],
                cwd=str(SCRIPTS_DIR),
                input="<details><summary>x</summary>y</details>",
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(bad_proc.returncode, 1)
            self.assertFalse(json.loads(bad_proc.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
