"""Command-line interface for the declarative capability and policy runtime."""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import blueprint, criteria, loader, runner, schema

STDIN_SENTINEL = "-"
PROG_NAME = "python3 -m agentic.capabilities"
JSON_INDENT = 2
MAX_FACTS_FILE_BYTES = 64 * 1024 * 1024
DEFAULT_SUMMARY_LIMIT = 200

CMD_LIST = "list"
CMD_SHOW = "show"
CMD_VALIDATE = "validate"
CMD_MATCH_EVENT = "match-event"
CMD_TUNE = "tune"
CMD_BLUEPRINT_DIFF = "blueprint-diff"
CMD_PLAN_RUN = "plan-run"
CMD_PLAN_WAVES = "plan-waves"
CMD_SHOULD_REPORT = "should-report"

ERR_KEY_ERROR = "error"
ERR_KEY_ERRORS = "errors"
ERR_KEY_CODE = "code"


def _dump_json(payload: Any, *, compact: bool = False) -> str:
    if compact:
        return json.dumps(payload, separators=(",", ":"), sort_keys=False) + "\n"
    return json.dumps(payload, indent=JSON_INDENT, sort_keys=False) + "\n"


def _emit_json(payload: Any, stream: Any = None, *, compact: bool = False) -> None:
    target = stream if stream is not None else sys.stdout
    target.write(_dump_json(payload, compact=compact))


def _write_out_file(raw_path: str, payload: Any, *, compact: bool) -> dict[str, Any]:
    path = Path(raw_path)
    if path.is_symlink():
        raise schema.SchemaValidationError(f"--out: symbolic links are not allowed ({raw_path})")
    encoded = _dump_json(payload, compact=compact).encode(schema.DEFAULT_ENCODING)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(encoded)
    except OSError as exc:
        raise schema.SchemaValidationError(f"--out: unable to write '{raw_path}' ({exc})") from exc
    return {
        "output_file": str(path),
        "output_bytes": len(encoded),
        "output_sha256": hashlib.sha256(encoded).hexdigest(),
    }


def _read_json_arg(raw_path: str, label: str, *, max_bytes: int | None = None) -> Any:
    try:
        if raw_path == STDIN_SENTINEL:
            if max_bytes is not None:
                text = sys.stdin.read(max_bytes + 1)
                if len(text.encode(schema.DEFAULT_ENCODING)) > max_bytes:
                    raise schema.SchemaValidationError(
                        f"{label}: input exceeds maximum size of {max_bytes} bytes"
                    )
            else:
                text = sys.stdin.read()
        else:
            path = Path(raw_path)
            if path.is_symlink():
                raise schema.SchemaValidationError(f"{label}: symbolic links are not allowed")
            if max_bytes is not None:
                size = path.stat().st_size
                if size > max_bytes:
                    raise schema.SchemaValidationError(
                        f"{label}: file size {size} bytes exceeds maximum {max_bytes} bytes"
                    )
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


def _cluster_region_map(raw_facts: Any) -> dict[str, str]:
    regions: dict[str, str] = {}
    items: list[tuple[str, Mapping[str, Any]]] = []
    if isinstance(raw_facts, Mapping) and isinstance(raw_facts.get("clusters"), list):
        raw_facts = raw_facts["clusters"]
    if isinstance(raw_facts, list):
        for entry in raw_facts:
            if not isinstance(entry, Mapping):
                continue
            name = str(entry.get("name") or entry.get("cluster") or entry.get("id") or "").strip()
            if name:
                items.append((name, entry))
    elif isinstance(raw_facts, Mapping):
        for name, entry in raw_facts.items():
            if isinstance(entry, Mapping):
                items.append((str(name), entry))
    for name, entry in items:
        raw_region = str(entry.get("region") or "").strip()
        raw_loc = str(entry.get("location") or "").strip()
        if raw_region:
            regions[name] = raw_region
        elif raw_loc:
            regions[name] = runner._strip_gcp_zone(raw_loc)  # noqa: SLF001
    return regions


def _filter_blueprint_diff_by_cohort(result: Mapping[str, Any], cohort: str) -> dict[str, Any]:
    clusters_meta = dict(result.get("clusters") or {})
    allowed_clusters = {
        c_name
        for c_name, meta in clusters_meta.items()
        if isinstance(meta, Mapping) and cohort in (meta.get("matched_cohorts") or [])
    }
    compliant = [r for r in (result.get("compliant") or []) if r.get("cluster") in allowed_clusters]
    drifted = [r for r in (result.get("drifted") or []) if r.get("cluster") in allowed_clusters]
    excepted = [r for r in (result.get("excepted") or []) if r.get("cluster") in allowed_clusters]
    expired = [
        r for r in (result.get("expired_exceptions") or []) if r.get("cluster") in allowed_clusters
    ]
    unevaluated = [
        r for r in (result.get("unevaluated") or []) if r.get("cluster") in allowed_clusters
    ]
    filtered = dict(result)
    filtered["clusters"] = {k: v for k, v in clusters_meta.items() if k in allowed_clusters}
    filtered["clusters_evaluated"] = len(allowed_clusters)
    filtered["compliant"] = compliant
    filtered["drifted"] = drifted
    filtered["excepted"] = excepted
    filtered["expired_exceptions"] = expired
    filtered["unevaluated"] = unevaluated
    filtered["summary"] = {
        "compliant": len(compliant),
        "drifted": len(drifted),
        "excepted": len(excepted),
        "expired_exceptions": len(expired),
        "unevaluated": len(unevaluated),
    }
    return filtered


def _summarize_blueprint_diff_fallback(
    result: Mapping[str, Any],
    *,
    facts: Any,
    summary: bool,
    only_drifted: bool,
    limit: int | None,
    group_by: str | None,
) -> dict[str, Any]:
    clusters_meta = dict(result.get("clusters") or {})
    compliant = list(result.get("compliant") or [])
    drifted = list(result.get("drifted") or [])
    excepted = list(result.get("excepted") or [])
    expired = list(result.get("expired_exceptions") or [])
    unevaluated = list(result.get("unevaluated") or [])
    warnings = list(result.get("warnings") or [])
    clusters_evaluated = int(result.get("clusters_evaluated") or len(clusters_meta))
    summary_counts = dict(result.get("summary") or {
        "compliant": len(compliant),
        "drifted": len(drifted),
        "excepted": len(excepted),
        "expired_exceptions": len(expired),
        "unevaluated": len(unevaluated),
    })

    grouped: dict[str, int] | None = None
    if group_by:
        counts: dict[str, int] = {}
        region_map = _cluster_region_map(facts) if group_by == "region" else {}
        for row in drifted:
            if group_by == "region":
                key = region_map.get(str(row.get("cluster") or ""), "unknown")
            else:
                key = str(row.get(group_by) or "unknown")
            counts[key] = counts.get(key, 0) + 1
        grouped = dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))

    eff_limit = limit
    if summary and eff_limit is None:
        eff_limit = DEFAULT_SUMMARY_LIMIT

    truncated = False

    def _cap(rows: list[Any]) -> list[Any]:
        nonlocal truncated
        if eff_limit is not None and len(rows) > eff_limit:
            truncated = True
            return rows[:eff_limit]
        return rows

    out: dict[str, Any] = {
        schema.KEY_SCHEMA: result.get(schema.KEY_SCHEMA, schema.BLUEPRINT_DIFF_SCHEMA),
        "evaluated_at": result.get("evaluated_at", ""),
        "clusters_evaluated": clusters_evaluated,
        "summary": summary_counts,
        "summarized": bool(summary or only_drifted or group_by),
        "only_drifted": bool(only_drifted),
    }
    if not summary and not only_drifted:
        out["clusters"] = clusters_meta
        out["compliant"] = _cap(compliant)
    out["drifted"] = _cap(drifted)
    if not only_drifted:
        out["excepted"] = _cap(excepted)
        out["expired_exceptions"] = _cap(expired)
        out["unevaluated"] = _cap(unevaluated)
        out["warnings"] = _cap(warnings)
    if eff_limit is not None:
        out["limit"] = eff_limit
    out["truncated"] = truncated
    if grouped is not None:
        out["group_by"] = group_by
        out["grouped"] = grouped
    return out


def _cmd_blueprint_diff(args: argparse.Namespace) -> int:
    if args.limit is not None and args.limit < 0:
        raise schema.SchemaValidationError("--limit must be >= 0")
    bp_doc = blueprint.load_blueprint(Path(args.blueprint))
    intent_doc = blueprint.load_intent(Path(args.intent)) if args.intent else None
    facts = _read_json_arg(args.facts, "--facts", max_bytes=MAX_FACTS_FILE_BYTES)
    now_dt = blueprint.parse_timestamp(args.now, "--now") if args.now else None
    result: Any = blueprint.diff_blueprint(bp_doc, facts, intent=intent_doc, now=now_dt)

    if args.cohort:
        result = _filter_blueprint_diff_by_cohort(result, args.cohort)

    wants_summary_view = bool(args.summary or args.only_drifted or args.group_by is not None)
    eff_limit = (
        args.limit
        if args.limit is not None
        else (DEFAULT_SUMMARY_LIMIT if args.summary else None)
    )
    if wants_summary_view:
        if args.group_by == "region" and isinstance(result.get("clusters"), Mapping):
            region_map = _cluster_region_map(facts)
            enriched_clusters: dict[str, Any] = {}
            for c_name, meta in result["clusters"].items():
                if isinstance(meta, Mapping) and not meta.get("region") and not meta.get("location"):
                    c_reg = region_map.get(str(c_name))
                    enriched_clusters[c_name] = {**meta, "region": c_reg} if c_reg else dict(meta)
                else:
                    enriched_clusters[c_name] = meta
            result = {**result, "clusters": enriched_clusters}
        summarize_fn = getattr(blueprint, "summarize_diff", None)
        summarized = None
        if callable(summarize_fn):
            try:
                sig = inspect.signature(summarize_fn)
                candidate_kwargs: dict[str, Any] = {
                    "only_drifted": bool(args.only_drifted),
                    "limit": eff_limit,
                    "group_by": args.group_by or "",
                }
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
                call_kwargs = (
                    candidate_kwargs
                    if accepts_var_kw
                    else {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
                )
                summarized = summarize_fn(result, **call_kwargs)
            except TypeError:
                summarized = None
        if summarized is None:
            result = _summarize_blueprint_diff_fallback(
                result,
                facts=facts,
                summary=bool(args.summary),
                only_drifted=bool(args.only_drifted),
                limit=eff_limit,
                group_by=args.group_by,
            )
        else:
            result = summarized
    elif eff_limit is not None:
        result = _summarize_blueprint_diff_fallback(
            result,
            facts=facts,
            summary=False,
            only_drifted=False,
            limit=eff_limit,
            group_by=None,
        )

    if args.cohort:
        result["cohort"] = args.cohort

    compact = bool(args.compact)
    if args.out:
        written = _write_out_file(args.out, result, compact=compact)
        _emit_json(
            {
                **written,
                "clusters_evaluated": result.get("clusters_evaluated", 0),
                "summary": result.get("summary", {}),
            },
            compact=True,
        )
        return schema.EXIT_OK
    _emit_json(result, compact=compact)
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
    if args.clusters_file is not None:
        if scope_override is None:
            scope_override = {}
        if not isinstance(scope_override, dict):
            raise schema.SchemaValidationError("--scope-json must be a JSON object")
        scope_override[runner.KEY_CLUSTERS_FILE] = args.clusters_file
    scope_shard: Any = None
    if args.scope_shard_json is not None:
        try:
            scope_shard = json.loads(args.scope_shard_json)
        except json.JSONDecodeError as exc:
            raise schema.SchemaValidationError(
                f"--scope-shard-json: invalid JSON ({exc})"
            ) from exc
    signal = _read_json_arg(args.signal, "--signal") if args.signal is not None else None
    snapshot = _read_json_arg(args.snapshot, "--snapshot") if args.snapshot is not None else None
    plan = runner.plan_run(
        pack,
        args.trigger,
        scope_override=scope_override,
        scope_shard=scope_shard,
        signal=signal,
        snapshot=snapshot,
        repo_dir=repo_dir,
        runtime_overlay_dir=_opt_path(args.runtime_overlay_dir),
        skills_dir=skills_dir,
        require_skill=skills_dir is not None,
        include_output_standard=not bool(args.no_output_standard),
        include_a2a_prompt=bool(args.include_a2a_prompt),
        user_prompt=args.prompt or "",
        force_report=bool(args.force_report),
        criteria_changed=bool(args.criteria_changed),
        run_id=args.run_id,
        tier=args.tier,
        submit_kind=args.submit_kind,
    )
    _emit_json(plan, compact=bool(args.compact))
    return schema.EXIT_OK


def _parse_waves_arg(raw: str) -> tuple[int, ...]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise schema.SchemaValidationError("--waves must be a comma-separated list of integers >= 1")
    values: list[int] = []
    for part in parts:
        if not part.isdigit() or int(part) < 1:
            raise schema.SchemaValidationError(f"--waves: invalid wave size '{part}'")
        values.append(int(part))
    return tuple(values)


def _cmd_plan_waves(args: argparse.Namespace) -> int:
    raw_targets = _read_json_arg(args.targets, "--targets", max_bytes=MAX_FACTS_FILE_BYTES)
    if isinstance(raw_targets, Mapping):
        for key in ("targets", "drifted", "clusters"):
            if isinstance(raw_targets.get(key), list):
                targets = raw_targets[key]
                break
        else:
            raise schema.SchemaValidationError(
                "--targets: expected a JSON list or an object with 'targets', 'drifted', or 'clusters'"
            )
    elif isinstance(raw_targets, list):
        targets = raw_targets
    else:
        raise schema.SchemaValidationError("--targets: expected a JSON list of clusters/objects")

    delivery: dict[str, Any] | None = None
    if args.pack:
        pack = loader.get_pack(
            args.pack,
            builtin_dir=_opt_path(args.builtin_dir),
            repo_dir=_opt_path(args.repo_dir),
        )
        raw_del = pack.data.get(schema.KEY_DELIVERY)
        if isinstance(raw_del, Mapping):
            delivery = dict(raw_del)

    kwargs: dict[str, Any] = {}
    if delivery is not None:
        overrides: dict[str, Any] = {}
        if args.group_by is not None:
            overrides[schema.KEY_GROUP_BY] = args.group_by
        if args.waves is not None:
            overrides[schema.KEY_WAVES] = list(_parse_waves_arg(args.waves))
        if args.max_clusters_per_pr is not None:
            overrides[schema.KEY_MAX_CLUSTERS_PER_PR] = args.max_clusters_per_pr
        if args.max_prs_per_run is not None:
            overrides[schema.KEY_MAX_PRS_PER_RUN] = args.max_prs_per_run
        if overrides:
            delivery = loader.merge_delivery(args.pack, delivery, overrides)
        kwargs["delivery"] = delivery
    else:
        if args.group_by is not None:
            kwargs["group_by"] = args.group_by
        if args.waves is not None:
            kwargs["waves"] = _parse_waves_arg(args.waves)
        if args.max_clusters_per_pr is not None:
            kwargs["max_clusters_per_pr"] = args.max_clusters_per_pr
        if args.max_prs_per_run is not None:
            kwargs["max_prs_per_run"] = args.max_prs_per_run

    plan = runner.plan_waves(targets, **kwargs)
    compact = bool(args.compact)
    if args.out:
        written = _write_out_file(args.out, plan, compact=compact)
        _emit_json(
            {
                **written,
                "total_targets": plan["total_targets"],
                "wave_count": plan["wave_count"],
                "batch_count": plan["batch_count"],
                "selected_batch_count": plan["selected_batch_count"],
                "deferred_batch_count": plan["deferred_batch_count"],
            },
            compact=True,
        )
        return schema.EXIT_OK
    _emit_json(plan, compact=compact)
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
    p_diff.add_argument("--summary", action="store_true")
    p_diff.add_argument("--only-drifted", action="store_true")
    p_diff.add_argument("--limit", type=int, default=None)
    p_diff.add_argument("--group-by", default=None, choices=("field", "cohort", "region", "cluster"))
    p_diff.add_argument("--cohort", default=None)
    p_diff.add_argument("--out", default=None)
    p_diff.add_argument("--compact", action="store_true")
    p_diff.set_defaults(handler=_cmd_blueprint_diff)

    p_plan = sub.add_parser(CMD_PLAN_RUN, help="Emit a kube-agents.capability-run/v1 plan.")
    p_plan.add_argument("--pack", required=True)
    p_plan.add_argument("--trigger", required=True, choices=sorted(schema.VALID_TRIGGERS))
    p_plan.add_argument("--scope-json", default=None)
    p_plan.add_argument("--scope-shard-json", default=None)
    p_plan.add_argument("--clusters-file", default=None)
    p_plan.add_argument("--signal", default=None)
    p_plan.add_argument("--snapshot", default=None)
    p_plan.add_argument("--repo-dir", default=None)
    p_plan.add_argument("--builtin-dir", default=None)
    p_plan.add_argument("--skills-dir", default=None)
    p_plan.add_argument("--runtime-overlay-dir", default=None)
    p_plan.add_argument("--no-output-standard", action="store_true")
    p_plan.add_argument("--include-a2a-prompt", action="store_true")
    p_plan.add_argument("--compact", action="store_true")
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

    p_waves = sub.add_parser(
        CMD_PLAN_WAVES,
        help="Bucket targets into deterministic canary/rollout waves and PR batches.",
    )
    p_waves.add_argument("--targets", required=True)
    p_waves.add_argument("--pack", default=None)
    p_waves.add_argument("--builtin-dir", default=None)
    p_waves.add_argument("--repo-dir", default=None)
    p_waves.add_argument(
        "--group-by", default=None, choices=sorted(schema.VALID_DELIVERY_GROUP_BY)
    )
    p_waves.add_argument("--waves", default=None)
    p_waves.add_argument("--max-clusters-per-pr", type=int, default=None)
    p_waves.add_argument("--max-prs-per-run", type=int, default=None)
    p_waves.add_argument("--out", default=None)
    p_waves.add_argument("--compact", action="store_true")
    p_waves.set_defaults(handler=_cmd_plan_waves)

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
