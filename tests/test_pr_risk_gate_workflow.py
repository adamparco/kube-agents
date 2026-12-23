"""Unit tests for the embedded verdict parser in kube-agents-pr-gate.yml."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import unittest
import urllib.error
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


def _extract_enricher_source() -> str:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    m = re.search(r'python3 - "\$\{EVENT_PATH\}" "\$\{TMP_EVENT\}" <<\'PY\'\n(.*?)\n\s+PY\b', text, re.DOTALL)
    assert m is not None, "could not extract python3 changed_files enricher block from workflow"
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
        "BOT_LOGIN": "kube-agents[bot]",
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
        self.assertIn("concurrency", data)
        job = data["jobs"]["kube-agents-preflight"]
        self.assertIsInstance(job.get("timeout-minutes"), int)
        # Every PR, including bot-authored and fork PRs, must earn its own result.
        self.assertNotIn("if", job)
        self.assertNotIn("github.head_ref", str(job))
        # No step should silently skip when API_URL is unset.
        for step in job["steps"]:
            self.assertNotIn("vars.KUBE_AGENTS_API_URL", str(step.get("if", "")))
        run_script = job["steps"][0]["run"]
        self.assertNotIn("/tmp/kube-agents-pr-event.json", run_script)
        self.assertIn("mktemp", run_script)

        # Verify bash preflight respects FAIL_OPEN when API_URL or API_KEY is empty.
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = Path(tmp) / "event.json"
            ev_path.write_text("{}", encoding="utf-8")
            base_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "API_URL": "https://gate.example.com",
                "API_KEY": "secret-token",
                "GITHUB_API_URL": "https://api.github.com",
                "EVENT_PATH": str(ev_path),
                "GH_TOKEN": "",
                "REPO": "org/repo",
                "PR_NUMBER": "42",
                "HEAD_SHA": "abcdef1234567890",
                "BOT_LOGIN": "kube-agents[bot]",
                "WAIT_SEC": "0",
                "FAIL_OPEN": "false",
                "RUNNER_TEMP": tmp,
            }
            for missing_key in ("API_URL", "API_KEY"):
                for fail_open, expected_rc in (("false", 1), ("true", 0)):
                    with self.subTest(missing=missing_key, fail_open=fail_open):
                        env = {**base_env, missing_key: "", "FAIL_OPEN": fail_open}
                        proc = subprocess.run(["bash", "-c", run_script], env=env, capture_output=True, text=True, check=False)
                        self.assertEqual(proc.returncode, expected_rc, proc.stdout + proc.stderr)

    def test_required_check_cannot_report_success_on_skip_or_notification_only(self) -> None:
        job = yaml.safe_load(WORKFLOW_PATH.read_text())["jobs"]["kube-agents-preflight"]
        self.assertNotIn("if", job, "a skipped required job reports success")
        self.assertIn("kube-agents-advisory", job["name"])
        self.assertIn("kube-agents-preflight", job["name"])
        self.assertIn("KUBE_AGENTS_PR_GATE_FAIL_OPEN", job["name"])
        self.assertIn("KUBE_AGENTS_PR_GATE_WAIT_SEC", job["name"])
        # GitHub expressions coerce an absent value to zero in a loose comparison.
        # Default the inputs in the job name just as in the runner environment.
        self.assertIn("(vars.KUBE_AGENTS_PR_GATE_WAIT_SEC || '1200') == '0'", job["name"])
        self.assertIn("(vars.KUBE_AGENTS_PR_GATE_FAIL_OPEN || 'false') == 'true'", job["name"])

    def test_watcher_delivery_requires_a_head_bound_bot_result_without_gateway_secrets(self) -> None:
        job = yaml.safe_load(WORKFLOW_PATH.read_text())["jobs"]["kube-agents-preflight"]
        step = job["steps"][0]
        self.assertIn("KUBE_AGENTS_PR_GATE_DELIVERY", step["env"].get("DELIVERY", ""))
        self.assertGreaterEqual(job["timeout-minutes"], 25)
        self.assertIn("1200", step["env"]["WAIT_SEC"])
        # Execute the real shell wrapper with no network: all these combinations must stop early.
        for mode, wait, message in (("watcher", "0", "positive"), ("watcher", "3", "BOT_LOGIN"),
                                    ("bogus", "30", "DELIVERY"), ("webhook", "-1", "WAIT_SEC")):
            with self.subTest(mode=mode, wait=wait):
                env = {"PATH": os.environ["PATH"], "API_URL": "", "API_KEY": "", "DELIVERY": mode,
                       "WAIT_SEC": wait, "FAIL_OPEN": "false", "BOT_LOGIN": "", "REPO": "org/repo",
                       "HEAD_SHA": "a" * 40, "PR_NUMBER": "2", "GH_TOKEN": "", "GITHUB_API_URL": "https://api.github.com"}
                proc = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True, timeout=5)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(message, proc.stdout + proc.stderr)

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

        # 4-space indented, tab-indented, blockquoted, multi-line comment wrapped, and line 3+ markers are ignored.
        self.assertEqual(classify("    <!-- kube-agents-pr-verdict:PASS -->\n- **Verdict:** `FAIL`\n"), "FAIL")
        self.assertEqual(classify("\t<!-- kube-agents-pr-verdict:PASS -->\n- **Verdict:** `FAIL`\n"), "FAIL")
        self.assertEqual(classify("> <!-- kube-agents-pr-verdict:PASS -->\n> Verdict: PASS\n"), "UNPARSED")
        self.assertEqual(
            classify("<!-- wrapper\n<!-- kube-agents-pr-verdict:PASS -->\n-->\n- **Verdict:** `FAIL`\n"),
            "FAIL",
        )
        self.assertEqual(
            classify("<!-- kube-agents-pr-gate:abcdef123456 -->\nSummary\n<!-- kube-agents-pr-verdict:PASS -->\n"),
            "UNPARSED",
        )
        # Conflicting top-level markers on lines 1-2 pick strictest (FAIL > PASS).
        self.assertEqual(
            classify("<!-- kube-agents-pr-verdict:PASS -->\n<!-- kube-agents-pr-verdict:FAIL -->\n"),
            "FAIL",
        )
        # Gate marker inside fenced block or indented line is rejected.
        has_marker = _load_helpers()["has_gate_marker"]
        self.assertFalse(has_marker("```\n<!-- kube-agents-pr-gate:abcdef123456 -->\n```\n"))
        self.assertFalse(has_marker("    <!-- kube-agents-pr-gate:abcdef123456 -->\n"))
        self.assertFalse(has_marker("<!-- open\n<!-- kube-agents-pr-gate:abcdef123456 -->\n-->\n"))
        self.assertTrue(has_marker("<!-- kube-agents-pr-gate:abcdef123456 -->\n<!-- kube-agents-pr-verdict:PASS -->\n"))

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

    def _run_poller(self, responses: list[object], env: dict[str, str] | None = None) -> int:
        src = _extract_poller_source()
        base_env = {
            "REPO": "org/repo",
            "PR_NUMBER": "42",
            "HEAD_SHA": "abcdef1234567890",
            "GH_TOKEN": "test-token",
            "BOT_LOGIN": "kube-agents[bot]",
            "WAIT_SEC": "0",
            "FAIL_OPEN": "false",
        }
        if env:
            base_env.update(env)
        with (
            mock.patch.dict(os.environ, base_env, clear=False),
            mock.patch("urllib.request.urlopen", side_effect=responses),
            mock.patch("time.sleep"),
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

        # PASS with matching BOT_LOGIN succeeds; wrong bot, non-Bot account, and unset BOT_LOGIN fail closed.
        ok = [{"id": 10, "user": bot, "body": f"{marker}\n<!-- kube-agents-pr-verdict:PASS -->"}]
        self.assertEqual(self._run_poller([_fake_response(ok)], {"BOT_LOGIN": "kube-agents"}), 0)
        self.assertEqual(self._run_poller([_fake_response(ok)], {"BOT_LOGIN": "other-bot"}), 1)
        spoof_user = [{"id": 11, "user": {"login": "kube-agents", "type": "User"}, "body": f"{marker}\n<!-- kube-agents-pr-verdict:PASS -->"}]
        self.assertEqual(self._run_poller([_fake_response(spoof_user)], {"BOT_LOGIN": "kube-agents"}), 1)
        self.assertEqual(self._run_poller([_fake_response(ok)], {"BOT_LOGIN": ""}), 1)
        self.assertEqual(self._run_poller([_fake_response(ok)], {"BOT_LOGIN": "", "FAIL_OPEN": "true"}), 0)

        for text in (f"{marker}\nVerdict: PASS", f"{marker}\n## Passed", "<!-- kube-agents-pr-verdict:PASS -->\n" + marker):
            with self.subTest(text=text):
                self.assertEqual(self._run_poller([_fake_response([{"user": bot, "body": text}])]), 1)

        # Plaintext http:// Link next header is rejected.
        http_next = _fake_response(
            [],
            link='<http://api.github.com/repos/org/repo/issues/42/comments?page=2>; rel="next"',
        )
        self.assertEqual(self._run_poller([http_next, _fake_response(ok)]), 1)

        # GHES GITHUB_API_URL pagination works on matching HTTPS host.
        ghes_p1 = _fake_response(
            [],
            link='<https://ghe.example.test/api/v3/repos/org/repo/issues/42/comments?page=2>; rel="next"',
        )
        self.assertEqual(
            self._run_poller([ghes_p1, _fake_response(ok)], {"GITHUB_API_URL": "https://ghe.example.test/api/v3"}),
            0,
        )

        # Latest matching bot comment wins by id even when an earlier comment passed.
        both = [
            {"id": 20, "user": bot, "body": f"{marker}\n<!-- kube-agents-pr-verdict:FAIL -->"},
            {"id": 10, "user": bot, "body": f"{marker}\n<!-- kube-agents-pr-verdict:PASS -->"},
        ]
        self.assertEqual(self._run_poller([_fake_response(both)]), 1)

        # Transient 502/429 errors retry with backoff instead of crashing on first error.
        err_502 = urllib.error.HTTPError("https://api.github.com/x", 502, "Bad Gateway", {}, io.BytesIO(b""))
        err_429 = urllib.error.HTTPError("https://api.github.com/x", 429, "Too Many", {"Retry-After": "1"}, io.BytesIO(b""))
        self.assertEqual(self._run_poller([err_502, err_429, _fake_response(ok)]), 0)

    def test_changed_files_enricher_paginates_and_validates_https_link(self) -> None:
        src = _extract_enricher_source()
        import sys as _sys

        def _run_enricher(responses: list[object], extra_env: dict[str, str] | None = None) -> dict[str, object]:
            with tempfile.TemporaryDirectory() as tmp:
                inp = Path(tmp) / "in.json"
                outp = Path(tmp) / "out.json"
                inp.write_text('{"action": "opened"}', encoding="utf-8")
                env = {
                    "REPO": "org/repo",
                    "PR_NUMBER": "7",
                    "GH_TOKEN": "tok",
                    "GITHUB_API_URL": "https://api.github.com",
                    **(extra_env or {}),
                }
                with (
                    mock.patch.dict(os.environ, env, clear=False),
                    mock.patch.object(_sys, "argv", ["enrich.py", str(inp), str(outp)]),
                    mock.patch("urllib.request.urlopen", side_effect=responses),
                    mock.patch("time.sleep"),
                ):
                    exec(compile(src, str(WORKFLOW_PATH), "exec"), {})  # noqa: S102
                return json.loads(outp.read_text(encoding="utf-8"))

        p1 = _fake_response(
            [{"filename": f"f{i}.yaml"} for i in range(100)],
            link='<https://api.github.com/repos/org/repo/pulls/7/files?per_page=100&page=2>; rel="next"',
        )
        p2 = _fake_response([{"filename": f"f{i}.yaml"} for i in range(100, 125)])
        ev = _run_enricher([p1, p2])
        self.assertEqual(len(ev["changed_files"]), 125)

        # Downgraded http:// or off-host next link drops changed_files rather than sending truncated list or leaking token.
        bad_scheme = _fake_response(
            [{"filename": "a.yaml"}],
            link='<http://api.github.com/repos/org/repo/pulls/7/files?page=2>; rel="next"',
        )
        self.assertNotIn("changed_files", _run_enricher([bad_scheme]))
        bad_host = _fake_response(
            [{"filename": "a.yaml"}],
            link='<https://evil.example/files?page=2>; rel="next"',
        )
        self.assertNotIn("changed_files", _run_enricher([bad_host]))


if __name__ == "__main__":
    unittest.main()
