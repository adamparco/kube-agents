"""CLI for `python3 -m agentic.verify`."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import autonomy, gate, killswitch, render
from .contract import (
    EXIT_FAIL,
    EXIT_INVALID,
    EXIT_PASS,
    VALID_MODES,
    ContractError,
    exit_code_for_verdict,
)

JSON_INDENT = 2
FORMAT_JSON = "json"
FORMAT_MD = "md"


def _read_text(path: str | None) -> str | None:
    if not path:
        return None
    return Path(path).read_text(encoding="utf-8")


def _read_json(path: str | None) -> Any:
    if not path:
        return None
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _read_context(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    stripped = raw.strip()
    if stripped.startswith("@"):
        data = json.loads(Path(stripped[1:]).read_text(encoding="utf-8"))
    elif Path(stripped).is_file():
        data = json.loads(Path(stripped).read_text(encoding="utf-8"))
    else:
        data = json.loads(stripped)
    if not isinstance(data, dict):
        raise ValueError("--context-json must be a JSON object")
    return data


def _read_receipts(path: str | None) -> list[dict[str, Any]]:
    if not path:
        return []
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("receipts", "command_receipts"):
            if isinstance(data.get(key), list):
                return [item for item in data[key] if isinstance(item, dict)]
    raise ValueError("--receipts must be a JSON list or object containing `receipts`")


def _render_summary(result: dict[str, Any]) -> dict[str, Any]:
    rendered_files = [
        {
            **{k: v for k, v in entry.items() if k not in ("before", "after")},
            "before_bytes": len(str(entry.get("before") or "").encode("utf-8")),
            "after_bytes": len(str(entry.get("after") or "").encode("utf-8")),
        }
        for entry in (result.get("rendered_files") or [])
        if isinstance(entry, dict)
    ]
    summary = {
        "rendered_formats": result.get("rendered_formats", []),
        "changed_files": result.get("changed_files", []),
        "changed_files_count": len(result.get("changed_files") or []),
        "diff_stats": result.get("diff_stats", {}),
        "objects_before_count": len(result.get("objects_before") or []),
        "objects_after_count": len(result.get("objects_after") or []),
        "rendered_files": rendered_files,
        "attribute_changes": result.get("attribute_changes", []),
        "disruption": result.get("disruption", ""),
        "errors": result.get("errors", []),
        "has_unknown": bool(result.get("has_unknown", False)),
    }
    if result.get("diff_truncated"):
        summary["diff_truncated"] = True
    return summary


def _dump_json(payload: Any, *, compact: bool = False) -> str:
    if compact:
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return json.dumps(payload, indent=JSON_INDENT, sort_keys=True)


def _validate_max_changed_files(value: int) -> int:
    if value < 1:
        raise ValueError("--max-changed-files must be >= 1")
    return value


def _cmd_render(args: argparse.Namespace) -> int:
    max_files = _validate_max_changed_files(args.max_changed_files)
    result = render.render_changes(
        repo_dir=args.repo,
        base_ref=args.base,
        head_ref=args.head,
        diff_text=_read_text(args.diff),
        plan_json=_read_json(args.plan_json),
        provider_schema=_read_json(args.provider_schema),
        no_hooks=args.no_hooks,
        max_changed_files=max_files,
    )
    compact = bool(args.compact)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        full_text = _dump_json(result, compact=compact) + "\n"
        encoded = full_text.encode("utf-8")
        out_path.write_bytes(encoded)
        stdout_payload = {
            **_render_summary(result),
            "output_file": str(out_path),
            "output_sha256": hashlib.sha256(encoded).hexdigest(),
        }
        print(_dump_json(stdout_payload, compact=compact))
        return EXIT_PASS
    stdout_payload = _render_summary(result) if args.summary else result
    print(_dump_json(stdout_payload, compact=compact))
    return EXIT_PASS


def _cmd_check(args: argparse.Namespace) -> int:
    rendered_data = _read_json(args.rendered)
    if rendered_data is not None and not isinstance(rendered_data, dict):
        raise ValueError("--rendered must be a JSON object")
    max_files = _validate_max_changed_files(args.max_changed_files)
    result = gate.run_check(
        args.contract,
        repo_dir=args.repo,
        base_ref=args.base,
        head_ref=args.head,
        diff_text=_read_text(args.diff),
        rendered_data=rendered_data,
        receipts=_read_receipts(args.receipts),
        context=_read_context(args.context_json),
        mode=args.mode,
        plan_json=args.plan_json,
        provider_schema=args.provider_schema,
        no_hooks=args.no_hooks,
        max_changed_files=max_files,
    )
    print(result.to_json(indent=JSON_INDENT))
    return exit_code_for_verdict(result.verdict)


def _cmd_preflight(args: argparse.Namespace) -> int:
    max_files = _validate_max_changed_files(args.max_changed_files)
    result, markdown = gate.run_preflight(
        repo_dir=args.repo,
        base_ref=args.base,
        head_ref=args.head,
        diff_text=_read_text(args.diff),
        contract=args.contract,
        receipts=_read_receipts(args.receipts),
        context=_read_context(args.context_json),
        plan_json=args.plan_json,
        provider_schema=args.provider_schema,
        no_hooks=args.no_hooks,
        max_changed_files=max_files,
    )
    if args.format == FORMAT_JSON:
        print(result.to_json(indent=JSON_INDENT))
    else:
        print(markdown, end="")
    return exit_code_for_verdict(result.verdict)


def _cmd_autonomy(args: argparse.Namespace) -> int:
    action = args.action
    if action == autonomy.ACTION_STATUS:
        out = autonomy.get_status(scope=args.scope, state_file=args.state_file)
    elif action == autonomy.ACTION_PAUSE:
        out = autonomy.pause(
            actor=args.actor,
            reason=args.reason,
            scope=args.scope,
            state_file=args.state_file,
            notify_broker=True,
        )
    elif action == autonomy.ACTION_RESUME:
        out = autonomy.resume(
            actor=args.actor,
            reason=args.reason,
            scope=args.scope,
            level=args.level,
            state_file=args.state_file,
            notify_broker=True,
        )
    elif action == autonomy.ACTION_SET:
        if not args.level:
            raise autonomy.AutonomyError("`autonomy set` requires --level")
        out = autonomy.set_level(
            level=args.level,
            actor=args.actor,
            reason=args.reason,
            scope=args.scope,
            state_file=args.state_file,
            notify_broker=True,
        )
    else:
        raise autonomy.AutonomyError(f"unknown autonomy action {action!r}")
    print(json.dumps(out, indent=JSON_INDENT, sort_keys=True))
    return EXIT_PASS


def _cmd_killswitch(args: argparse.Namespace) -> int:
    repos_arg: list[str] | None = None
    if args.repos:
        repos_arg = []
        for item in args.repos:
            for part in str(item).split(","):
                cleaned = part.strip()
                if cleaned:
                    repos_arg.append(cleaned)
    out = killswitch.run_killswitch(
        repo=args.repo,
        repos=repos_arg,
        repos_file=args.repos_file,
        all_managed_repos=args.all_managed_repos,
        forge_name=args.forge,
        actor=args.actor,
        reason=args.reason,
        execute=args.execute,
        scope=args.scope,
        state_file=args.state_file,
        api_base=args.api_base,
        token_env=args.token_env,
        max_workers=args.max_workers,
        state_cursor=args.state_cursor,
        max_mutations_per_minute=args.max_mutations_per_minute,
        via_broker=args.via_broker,
    )
    print(json.dumps(out, indent=JSON_INDENT, sort_keys=True))
    has_errors = bool(out.get("errors"))
    is_truncated = bool(out.get("truncated")) or any(
        isinstance(item, dict) and bool(item.get("truncated"))
        for item in (out.get("results") or {}).values()
    )
    broker_unreported = (
        bool(args.execute)
        and bool(out.get("via_broker"))
        and (out.get("autonomy") or {}).get("scope") == autonomy.SCOPE_GLOBAL
        and (out.get("autonomy") or {}).get("broker_reported") is False
    )
    if has_errors or is_truncated or broker_unreported:
        return EXIT_FAIL
    return EXIT_PASS


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentic.verify", description="Universal verification gate and autonomy controls.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_render = sub.add_parser("render", help="Render changed YAML, Helm, Kustomize, Terraform, and KCC inputs.")
    p_render.add_argument("--repo", default=None, help="Path to a git repository.")
    p_render.add_argument("--base", default=None, help="Base git ref (default: HEAD~1).")
    p_render.add_argument("--head", default=None, help="Head git ref (default: working tree).")
    p_render.add_argument("--diff", default=None, help="Path to a unified diff file.")
    p_render.add_argument("--plan-json", default=None, help="Path to `tofu`/`terraform show -json` output.")
    p_render.add_argument("--provider-schema", default=None, help="Path to `providers schema -json` cache.")
    p_render.add_argument("--no-hooks", action="store_true", help="Pass --no-hooks to `helm template`.")
    p_render.add_argument(
        "--max-changed-files",
        type=int,
        default=render.DEFAULT_MAX_CHANGED_FILES,
        help=f"Fail closed when more than this many files changed (default: {render.DEFAULT_MAX_CHANGED_FILES}).",
    )
    p_render.add_argument("--summary", action="store_true", help="Emit a compact summary omitting raw rendered YAML and full objects.")
    p_render.add_argument("--compact", action="store_true", help="Emit compact single-line JSON without indentation.")
    p_render.add_argument("--out", default=None, help="Write full render JSON to this file and print a summary to stdout.")
    p_render.set_defaults(func=_cmd_render)

    p_check = sub.add_parser("check", help="Evaluate a verification contract and emit `kube-agents.verify/v1`.")
    p_check.add_argument("--contract", required=True, help="Path to verify contract or capability.yaml.")
    p_check.add_argument("--repo", default=None, help="Path to a git repository.")
    p_check.add_argument("--base", default=None, help="Base git ref.")
    p_check.add_argument("--head", default=None, help="Head git ref.")
    p_check.add_argument("--diff", default=None, help="Path to a unified diff file.")
    p_check.add_argument("--rendered", default=None, help="Path to pre-rendered JSON from `render`.")
    p_check.add_argument("--receipts", default=None, help="Path to JSON command receipts.")
    p_check.add_argument("--context-json", default=None, help="Inline JSON object or path to context file.")
    p_check.add_argument("--plan-json", default=None, help="Path to `tofu`/`terraform show -json` output.")
    p_check.add_argument("--provider-schema", default=None, help="Path to `providers schema -json` cache.")
    p_check.add_argument("--mode", choices=VALID_MODES, default=None, help="Override verification mode.")
    p_check.add_argument("--no-hooks", action="store_true", help="Pass --no-hooks to `helm template`.")
    p_check.add_argument(
        "--max-changed-files",
        type=int,
        default=render.DEFAULT_MAX_CHANGED_FILES,
        help=f"Fail closed when more than this many files changed (default: {render.DEFAULT_MAX_CHANGED_FILES}).",
    )
    p_check.set_defaults(func=_cmd_check)

    p_pre = sub.add_parser("preflight", help="Render, check, and risk-grade a PR range.")
    p_pre.add_argument("--repo", required=True, help="Path to a git repository.")
    p_pre.add_argument("--base", default=None, help="Base git ref.")
    p_pre.add_argument("--head", default=None, help="Head git ref.")
    p_pre.add_argument("--diff", default=None, help="Path to a unified diff file.")
    p_pre.add_argument("--contract", default=None, help="Optional verification contract YAML.")
    p_pre.add_argument("--receipts", default=None, help="Optional JSON file containing command receipts.")
    p_pre.add_argument("--context-json", default=None, help="Inline JSON object or path to context file.")
    p_pre.add_argument("--plan-json", default=None, help="Path to `tofu`/`terraform show -json` output.")
    p_pre.add_argument("--provider-schema", default=None, help="Path to `providers schema -json` cache.")
    p_pre.add_argument("--format", choices=(FORMAT_MD, FORMAT_JSON), default=FORMAT_MD, help="Output format.")
    p_pre.add_argument("--no-hooks", action="store_true", help="Pass --no-hooks to `helm template`.")
    p_pre.add_argument(
        "--max-changed-files",
        type=int,
        default=render.DEFAULT_MAX_CHANGED_FILES,
        help=f"Fail closed when more than this many files changed (default: {render.DEFAULT_MAX_CHANGED_FILES}).",
    )
    p_pre.set_defaults(func=_cmd_preflight)

    p_auto = sub.add_parser("autonomy", help="Inspect or change cross-platform autonomy state.")
    p_auto.add_argument("action", choices=(autonomy.ACTION_STATUS, autonomy.ACTION_PAUSE, autonomy.ACTION_RESUME, autonomy.ACTION_SET))
    p_auto.add_argument("--level", choices=autonomy.VALID_LEVELS, default=None, help="Target autonomy level.")
    p_auto.add_argument("--scope", default=autonomy.SCOPE_GLOBAL, help="Scope or environment name.")
    p_auto.add_argument("--actor", default="operator", help="Slack ID, email, or generic actor identifier.")
    p_auto.add_argument("--reason", default="", help="Reason recorded in the audit log.")
    p_auto.add_argument("--state-file", default=None, help="Path to dial/autonomy JSON state file.")
    p_auto.set_defaults(func=_cmd_autonomy)

    p_kill = sub.add_parser("killswitch", help="Pause autonomy and clear auto-merge marks across open PRs/MRs.")
    p_kill.add_argument("--repo", default=None, help="Local git repo path, URL, or owner/repo slug.")
    p_kill.add_argument("--repos", nargs="+", default=None, help="One or more repository slugs/URLs (space- or comma-separated).")
    p_kill.add_argument("--repos-file", default=None, help="File listing one repository per line (or comma-separated).")
    p_kill.add_argument("--all-managed-repos", action="store_true", help="Read all managed repositories via `gitops_workspace.get_managed_repos()`.")
    p_kill.add_argument("--forge", choices=killswitch.SUPPORTED_FORGES, default=killswitch.DEFAULT_FORGE)
    p_kill.add_argument("--api-base", default="", help="Override forge API base URL.")
    p_kill.add_argument("--token-env", default=killswitch.FORGE_AUTH_TOKEN_ENV, help="Env var holding the forge token.")
    p_kill.add_argument("--state-file", default=None, help="Path to autonomy state JSON file.")
    p_kill.add_argument("--state-cursor", default=None, help="Checkpoint JSON file for resuming multi-repo runs.")
    p_kill.add_argument("--max-workers", type=int, default=killswitch.DEFAULT_MAX_WORKERS, help="Max concurrent repositories to process (default: 4).")
    p_kill.add_argument(
        "--max-mutations-per-minute",
        type=int,
        default=killswitch.DEFAULT_MAX_MUTATIONS_PER_MINUTE,
        help="Cap write mutations per minute in direct mode (default: 60).",
    )
    p_kill.add_argument(
        "--via-broker",
        dest="via_broker",
        action="store_true",
        default=None,
        help="Route `clear-automerge-marks` through the credential broker (default when CREDENTIAL_PROXY_URL is set).",
    )
    p_kill.add_argument("--no-via-broker", dest="via_broker", action="store_false", help="Call the forge API directly instead of the broker.")
    p_kill.add_argument("--scope", default=autonomy.SCOPE_GLOBAL, help="Scope to pause.")
    p_kill.add_argument("--actor", default="operator", help="Actor identifier recorded on pause.")
    p_kill.add_argument("--reason", default=killswitch.DEFAULT_REASON, help="Reason recorded on pause and status reset.")
    p_kill.add_argument("--execute", action="store_true", help="Apply changes (default is dry-run).")
    p_kill.set_defaults(func=_cmd_killswitch)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ContractError, autonomy.AutonomyError, killswitch.KillSwitchError, OSError, ValueError) as exc:
        print(f"agentic.verify: {exc}", file=sys.stderr)
        return EXIT_INVALID
