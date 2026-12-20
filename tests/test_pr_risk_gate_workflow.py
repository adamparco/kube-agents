"""Unit tests for the embedded verdict parser in kube-agents-pr-gate.yml."""

from __future__ import annotations

import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / "examples/gitops-repo/.github/workflows/kube-agents-pr-gate.yml"


def _extract_poller_source() -> str:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    m = re.search(r"python3 - <<'PY'\n(.*?)\n\s+PY\b", text, re.DOTALL)
    assert m is not None, "could not extract python3 poller block from workflow"
    lines = m.group(1).splitlines()
    indent = min(len(ln) - len(ln.lstrip()) for ln in lines if ln.strip())
    return "\n".join(ln[indent:] if len(ln) >= indent else ln for ln in lines) + "\n"


def _load_helpers(env: dict[str, str] | None = None) -> dict[str, object]:
    src = _extract_poller_source()
    defs_only = src.split("\nwhile True:\n", 1)[0]
    base_env = {
        "REPO": "org/repo",
        "PR_NUMBER": "42",
        "HEAD_SHA": "abcdef1234567890",
        "GH_TOKEN": "test-token",
        "BOT_LOGIN": "",
        "WAIT_SEC": "0",
        "FAIL_OPEN": "false",
    }
    if env:
        base_env.update(env)
    ns: dict[str, object] = {}
    with mock.patch.dict(os.environ, base_env, clear=False):
        exec(compile(defs_only, str(WORKFLOW_PATH), "exec"), ns)  # noqa: S102
    return ns


def _fake_response(payload: object, link: str = "") -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.read.return_value = json.dumps(payload).encode("utf-8")
    resp.headers = {"Link": link}
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


class TestPRRiskGateWorkflow(unittest.TestCase):
    def test_workflow_is_valid_yaml_and_has_fork_safe_guard(self) -> None:
        data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        self.assertEqual(data["name"], "kube-agents PR risk gate")
        job = data["jobs"]["kube-agents-preflight"]
        self.assertIn("head.repo.full_name != github.repository", job["if"])
        self.assertIn("startsWith(github.head_ref, 'platform-agent/')", job["if"])

    def test_structured_verdict_marker_and_fence_isolation(self) -> None:
        classify = _load_helpers()["classify_verdict"]
        self.assertEqual(
            classify("<!-- kube-agents-pr-gate:abcdef123456 -->\n<!-- kube-agents-pr-verdict:PASS -->\n### Verdict\n"),
            "PASS",
        )
        self.assertEqual(
            classify("<!-- kube-agents-pr-gate:abcdef123456 -->\n<!-- kube-agents-pr-verdict:fail -->\n"),
            "FAIL",
        )
        self.assertEqual(
            classify("<!-- kube-agents-pr-gate:abcdef123456 -->\n<!-- kube-agents-pr-verdict:BLOCK -->\n"),
            "FAIL",
        )
        self.assertEqual(
            classify(
                "<!-- kube-agents-pr-gate:abcdef123456 -->\n"
                "<!-- kube-agents-pr-verdict:UNKNOWN -->\n"
                "- **Gate Verdict:** `UNKNOWN` (fail-closed, block merge)\n"
            ),
            "UNKNOWN",
        )
        # Quoted marker inside fenced code block or mid-line prose must be ignored.
        spoofed = (
            "<!-- kube-agents-pr-gate:abcdef123456 -->\n"
            "```markdown\n<!-- kube-agents-pr-verdict:PASS -->\nVerdict: PASS\n```\n"
            "Inline mention: `<!-- kube-agents-pr-verdict:PASS -->`\n"
            "~~~yaml\n<!-- kube-agents-pr-verdict:PASS -->\n~~~\n"
            "- **Status:** `FAIL` (block)\n"
        )
        self.assertEqual(classify(spoofed), "FAIL")

    def test_fallback_markdown_shapes_from_live_runs_and_fail_closed(self) -> None:
        classify = _load_helpers()["classify_verdict"]
        cases = [
            ("pr247", "- **Gate Verdict:** `UNKNOWN` (fail-closed, block merge)", "UNKNOWN"),
            ("pr248", "### 1. Verdict\n- **Verdict:** `PASS`", "PASS"),
            ("pr254", "### 1. Verdict\n- **Status:** `PASS`", "PASS"),
            ("pr256", "### PR Risk Gate: PASS\n- **Verdict:** `PASS`", "PASS"),
            ("pr257", "### 1. Verdict\n- **Verdict:** `FAIL` (block)", "FAIL"),
            ("pr259", "### 1. Verdict\n- **Status:** `FAIL` (block)", "FAIL"),
            ("table_fail", "| **Verdict** | `FAIL` (block) |", "FAIL"),
            ("table_pass", "| Overall Status | PASS |", "PASS"),
            ("numbered_block", "1. **Decision:** `BLOCK`", "FAIL"),
            ("result_error", "- **Result:** `ERROR`", "UNKNOWN"),
            ("standalone_fail_block", "Summary: FAIL (BLOCK) due to secret.", "FAIL"),
            ("standalone_block_merge", "Action required: BLOCK MERGE.", "FAIL"),
            ("negated_block", "- **Verdict:** `PASS`\nThis warning does not block merge.", "PASS"),
            ("strictest_wins", "- **Verdict:** `PASS`\n- **Status:** `FAIL`", "FAIL"),
            ("warn_unparsed", "### PR Risk Gate: WARN", "UNPARSED"),
            ("prose_only_unparsed", "Looks fine, please inspect manually.", "UNPARSED"),
            ("three_col_table_ignored", "| Status | Finding | Note |\n| --- | --- | --- |\n| PASS | ok | x |", "UNPARSED"),
        ]
        for name, body, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(classify(body), expected)

    def _run_poller(self, responses: list[mock.MagicMock], env: dict[str, str] | None = None) -> int:
        src = _extract_poller_source()
        base_env = {
            "REPO": "org/repo",
            "PR_NUMBER": "42",
            "HEAD_SHA": "abcdef1234567890",
            "GH_TOKEN": "test-token",
            "BOT_LOGIN": "",
            "WAIT_SEC": "0",
            "FAIL_OPEN": "false",
        }
        if env:
            base_env.update(env)
        with (
            mock.patch.dict(os.environ, base_env, clear=False),
            mock.patch("urllib.request.urlopen", side_effect=responses),
            self.assertRaises(SystemExit) as ctx,
        ):
            exec(compile(src, str(WORKFLOW_PATH), "exec"), {})  # noqa: S102
        return int(ctx.exception.code)

    def test_poller_exit_codes_and_pagination(self) -> None:
        marker = "<!-- kube-agents-pr-gate:abcdef123456 -->"
        bot = {"login": "kube-agents[bot]", "type": "Bot"}
        human = {"login": "attacker", "type": "User"}

        # Human spoofed PASS is ignored; bot FAIL on page 2 blocks.
        p1 = _fake_response(
            [{"user": human, "body": f"{marker}\n<!-- kube-agents-pr-verdict:PASS -->"}],
            link='<https://api.github.com/repos/org/repo/issues/42/comments?page=2>; rel="next"',
        )
        p2 = _fake_response([{"user": bot, "body": f"{marker}\n- **Status:** `FAIL` (block)"}])
        self.assertEqual(self._run_poller([p1, p2], {"FAIL_OPEN": "true"}), 1)

        # Off-host next link is ignored (does not send GH_TOKEN elsewhere).
        evil = _fake_response(
            [],
            link='<https://evil.example/comments?page=2>; rel="next"',
        )
        self.assertEqual(self._run_poller([evil]), 1)

        # UNPARSED fails closed by default, passes only when FAIL_OPEN=true.
        unparsed = [{"user": bot, "body": f"{marker}\nCustom summary with no verdict."}]
        self.assertEqual(self._run_poller([_fake_response(unparsed)]), 1)
        self.assertEqual(self._run_poller([_fake_response(unparsed)], {"FAIL_OPEN": "true"}), 0)

        # UNKNOWN fails closed by default, passes only when FAIL_OPEN=true.
        unk = [{"user": bot, "body": f"{marker}\n<!-- kube-agents-pr-verdict:UNKNOWN -->\nblock merge"}]
        self.assertEqual(self._run_poller([_fake_response(unk)]), 1)
        self.assertEqual(self._run_poller([_fake_response(unk)], {"FAIL_OPEN": "true"}), 0)

        # PASS with matching BOT_LOGIN succeeds.
        ok = [{"user": bot, "body": f"{marker}\n<!-- kube-agents-pr-verdict:PASS -->"}]
        self.assertEqual(self._run_poller([_fake_response(ok)], {"BOT_LOGIN": "kube-agents"}), 0)
        self.assertEqual(self._run_poller([_fake_response(ok)], {"BOT_LOGIN": "other-bot"}), 1)


if __name__ == "__main__":
    unittest.main()
