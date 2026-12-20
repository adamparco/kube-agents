"""Command-line interface for the declarative capability and policy runtime."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import blueprint, criteria, loader, runner, schema

STDIN_SENTINEL = "-"
PROG_NAME = "python3 -m agentic.capabilities"
JSON_INDENT = 2

CMD_LIST = "list"
CMD_SHOW = "show"
CMD_VALIDATE = "validate"
CMD_MATCH_EVENT = "match-event"
CMD_TUNE = "tune"
CMD_BLUEPRINT_DIFF = "blueprint-diff"
CMD_PLAN_RUN = "plan-run"
CMD_SHOULD_REPORT = "should-report"

ERR_KEY_ERROR = "error"
ERR_KEY_ERRORS = "errors"
ERR_KEY_CODE = "code"


def _emit_json(payload: Any, stream: Any = None) -> None:
    target = stream if stream is not None else sys.stdout
    target.write(json.dumps(payload, indent=JSON_INDENT, sort_keys=False) + "\n")


def _read_json_arg(raw_path: str, label: str) -> Any:
    try:
        if raw_path == STDIN_SENTINEL:
            text = sys.stdin.read()
        else:
            path = Path(raw_path)
            if path.is_symlink():
                raise schema.SchemaValidationError(f"{label}: symbolic links are not allowed")
            text = path.read_text(encoding=schema.DEFAULT_ENCODING)
    except OSError as exc:
        raise schema.SchemaValidationError(f"{label}: unable to read '{raw_path}' ({exc})") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise schema.SchemaValidationError(f"{label}: invalid JSON ({exc})") from exc


def _opt_path(raw: str | None) -> Path | None:
    return Path(raw) if raw is not None else None


def _cmd_list(args: argparse.Namespace) -> int:
    rows = loader.list_packs(
        builtin_dir=_opt_path(args.builtin_dir),
        repo_dir=_opt_path(args.repo_dir),
        runtime_overlay_dir=_opt_path(args.runtime_overlay_dir),
        kind=args.kind,
    )
    _emit_json(rows)
    return schema.EXIT_OK


def _cmd_show(args: argparse.Namespace) -> int:
    name = (args.pack or args.pack_name or "").strip()
    if not name:
        raise schema.SchemaValidationError("show requires a pack name (positional or --pack <name>)")
    pack = loader.get_pack(
        name,
        builtin_dir=_opt_path(args.builtin_dir),
        repo_dir=_opt_path(args.repo_dir),
    )
    _emit_json(
        {
            "name": pack.name,
            "manifest_path": str(pack.manifest_path),
            "pack_dir": str(pack.pack_dir),
            "reference_paths": {k: str(v[1]) for k, v in sorted(pack.reference_paths.items())},
            "capability": pack.data,
        }
    )
    return schema.EXIT_OK


def _cmd_validate(args: argparse.Namespace) -> int:
    report = loader.validate_all(
        builtin_dir=_opt_path(args.builtin_dir),
        repo_dir=_opt_path(args.repo_dir),
        skills_dir=_opt_path(args.skills_dir),
    )
    _emit_json(report)
    if report[loader.KEY_POLICY_ERRORS]:
        return schema.EXIT_POLICY_REFUSED
    if report[loader.KEY_ERRORS]:
        return schema.EXIT_INVALID
    return schema.EXIT_OK


def _cmd_match_event(args: argparse.Namespace) -> int:
    signal = _read_json_arg(args.signal, "--signal")
    packs = loader.discover_packs(
        builtin_dir=_opt_path(args.builtin_dir),
        repo_dir=_opt_path(args.repo_dir),
    )
    matches = runner.match_event(signal, packs)
    _emit_json(matches)
    return schema.EXIT_OK


def _cmd_tune(args: argparse.Namespace) -> int:
    repo_dir = _opt_path(args.repo_dir)
    pack = loader.get_pack(
        args.pack,
        builtin_dir=_opt_path(args.builtin_dir),
        repo_dir=repo_dir,
    )
    result = criteria.tune_criteria(
        pack.data,
        list(args.set_values or []),
        reason=args.reason or "",
        repo_dir=repo_dir,
        runtime_overlay_dir=_opt_path(args.runtime_overlay_dir),
        apply=bool(args.apply),
    )
    _emit_json(result)
    return schema.EXIT_OK


def _cmd_blueprint_diff(args: argparse.Namespace) -> int:
    bp_doc = blueprint.load_blueprint(Path(args.blueprint))
    intent_doc = blueprint.load_intent(Path(args.intent)) if args.intent else None
    facts = _read_json_arg(args.facts, "--facts")
    now_dt = blueprint.parse_timestamp(args.now, "--now") if args.now else None
    result = blueprint.diff_blueprint(bp_doc, facts, intent=intent_doc, now=now_dt)
    _emit_json(result)
    return schema.EXIT_OK


def _cmd_plan_run(args: argparse.Namespace) -> int:
    repo_dir = _opt_path(args.repo_dir)
    skills_dir = _opt_path(args.skills_dir)
    pack = loader.get_pack(
        args.pack,
        builtin_dir=_opt_path(args.builtin_dir),
        repo_dir=repo_dir,
    )
    scope_override: Any = None
    if args.scope_json is not None:
        try:
            scope_override = json.loads(args.scope_json)
        except json.JSONDecodeError as exc:
            raise schema.SchemaValidationError(f"--scope-json: invalid JSON ({exc})") from exc
    signal = _read_json_arg(args.signal, "--signal") if args.signal is not None else None
    snapshot = _read_json_arg(args.snapshot, "--snapshot") if args.snapshot is not None else None
    plan = runner.plan_run(
        pack,
        args.trigger,
        scope_override=scope_override,
        signal=signal,
        snapshot=snapshot,
        repo_dir=repo_dir,
        runtime_overlay_dir=_opt_path(args.runtime_overlay_dir),
        skills_dir=skills_dir,
        require_skill=skills_dir is not None,
        user_prompt=args.prompt or "",
        force_report=bool(args.force_report),
        criteria_changed=bool(args.criteria_changed),
        run_id=args.run_id,
        tier=args.tier,
        submit_kind=args.submit_kind,
    )
    _emit_json(plan)
    return schema.EXIT_OK


def _cmd_should_report(args: argparse.Namespace) -> int:
    pack = loader.get_pack(
        args.pack,
        builtin_dir=_opt_path(args.builtin_dir),
        repo_dir=_opt_path(args.repo_dir),
    )
    decision = runner.should_report(
        pack.data,
        args.status,
        trigger=args.trigger,
        criteria_changed=bool(args.criteria_changed),
        force_report=bool(args.force_report),
    )
    _emit_json(decision)
    return schema.EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME,
        description="Declarative capability pack and fleet policy runtime.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser(CMD_LIST, help="List discovered capability packs.")
    p_list.add_argument("--builtin-dir", default=None)
    p_list.add_argument("--repo-dir", default=None)
    p_list.add_argument("--runtime-overlay-dir", default=None)
    p_list.add_argument("--kind", default=None, choices=sorted(schema.VALID_KINDS))
    p_list.set_defaults(handler=_cmd_list)

    p_show = sub.add_parser(CMD_SHOW, help="Show a resolved capability pack manifest and reference paths.")
    p_show.add_argument("pack_name", nargs="?", default=None, help="Capability pack name.")
    p_show.add_argument("--pack", default=None, help="Capability pack name (alias for positional argument).")
    p_show.add_argument("--builtin-dir", default=None)
    p_show.add_argument("--repo-dir", default=None)
    p_show.set_defaults(handler=_cmd_show)

    p_val = sub.add_parser(CMD_VALIDATE, help="Validate packs, overlays, blueprint, and intent.")
    p_val.add_argument("--builtin-dir", default=None)
    p_val.add_argument("--repo-dir", default=None)
    p_val.add_argument("--skills-dir", default=None)
    p_val.set_defaults(handler=_cmd_validate)

    p_match = sub.add_parser(CMD_MATCH_EVENT, help="Match a signal JSON against pack triggers.")
    p_match.add_argument("--signal", required=True)
    p_match.add_argument("--builtin-dir", default=None)
    p_match.add_argument("--repo-dir", default=None)
    p_match.set_defaults(handler=_cmd_match_event)

    p_tune = sub.add_parser(CMD_TUNE, help="Preview or apply criteria overlay edits for a pack.")
    p_tune.add_argument("--pack", required=True)
    p_tune.add_argument("--set", dest="set_values", action="append", required=True)
    p_tune.add_argument("--reason", default="")
    p_tune.add_argument("--repo-dir", default=None)
    p_tune.add_argument("--builtin-dir", default=None)
    p_tune.add_argument("--runtime-overlay-dir", default=None)
    p_tune.add_argument("--apply", action="store_true")
    p_tune.set_defaults(handler=_cmd_tune)

    p_diff = sub.add_parser(CMD_BLUEPRINT_DIFF, help="Diff cluster facts against a blueprint.")
    p_diff.add_argument("--blueprint", required=True)
    p_diff.add_argument("--facts", required=True)
    p_diff.add_argument("--intent", default=None)
    p_diff.add_argument("--now", default=None)
    p_diff.set_defaults(handler=_cmd_blueprint_diff)

    p_plan = sub.add_parser(CMD_PLAN_RUN, help="Emit a kube-agents.capability-run/v1 plan.")
    p_plan.add_argument("--pack", required=True)
    p_plan.add_argument("--trigger", required=True, choices=sorted(schema.VALID_TRIGGERS))
    p_plan.add_argument("--scope-json", default=None)
    p_plan.add_argument("--signal", default=None)
    p_plan.add_argument("--snapshot", default=None)
    p_plan.add_argument("--repo-dir", default=None)
    p_plan.add_argument("--builtin-dir", default=None)
    p_plan.add_argument("--skills-dir", default=None)
    p_plan.add_argument("--runtime-overlay-dir", default=None)
    p_plan.add_argument("--prompt", default="")
    p_plan.add_argument("--force-report", action="store_true")
    p_plan.add_argument("--criteria-changed", action="store_true")
    p_plan.add_argument("--run-id", default=None)
    p_plan.add_argument("--tier", default=None)
    p_plan.add_argument(
        "--submit-kind",
        default=runner.A2A_SUBMIT_KIND_TOP,
        choices=sorted(runner.VALID_A2A_SUBMIT_KINDS),
    )
    p_plan.set_defaults(handler=_cmd_plan_run)

    p_rep = sub.add_parser(CMD_SHOULD_REPORT, help="Decide whether a run outcome should report.")
    p_rep.add_argument("--pack", required=True)
    p_rep.add_argument("--status", required=True, choices=sorted(schema.VALID_RUN_STATUSES))
    p_rep.add_argument("--trigger", default=None, choices=sorted(schema.VALID_TRIGGERS))
    p_rep.add_argument("--criteria-changed", action="store_true")
    p_rep.add_argument("--force-report", action="store_true")
    p_rep.add_argument("--builtin-dir", default=None)
    p_rep.add_argument("--repo-dir", default=None)
    p_rep.set_defaults(handler=_cmd_should_report)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, execute the selected subcommand, and return an exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except schema.CapabilityError as exc:
        _emit_json(
            {
                ERR_KEY_CODE: exc.error_code,
                ERR_KEY_ERROR: str(exc),
                ERR_KEY_ERRORS: exc.errors,
            },
            stream=sys.stderr,
        )
        return exc.exit_code
    except Exception as exc:  # noqa: BLE001
        _emit_json(
            {
                ERR_KEY_CODE: schema.ERR_CODE_RUNTIME,
                ERR_KEY_ERROR: f"{type(exc).__name__}: {exc}",
                ERR_KEY_ERRORS: [f"{type(exc).__name__}: {exc}"],
            },
            stream=sys.stderr,
        )
        return schema.EXIT_ERROR
