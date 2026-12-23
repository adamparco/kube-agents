"""CLI entry point for ``python3 -m agentic.ledger``."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, Sequence

from . import aggregator, evidence, refinement, schema, server
from .store import (
    DEFAULT_FINDINGS_RETENTION_DAYS,
    DEFAULT_PRUNE_BATCH_SIZE,
    DEFAULT_RETENTION_DAYS,
    OutcomeStore,
    import_legacy_directory,
    migrate_legacy_ledger,
    resolve_ledger_db_path,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_INVALID = 2
STDIN_SENTINEL = "-"
MAX_INPUT_BYTES = 16 * 1024 * 1024


def _emit_error(message: str, code: int) -> int:
    print(json.dumps({"error": message}, allow_nan=False), file=sys.stderr)
    return code


def _open_store(args: argparse.Namespace) -> OutcomeStore:
    store = OutcomeStore(args.db)
    legacy_source = getattr(args, "_legacy_source_db", None)
    if legacy_source is not None:
        migrate_legacy_ledger(legacy_source, Path(args.db), store)
    return store


def _reject_json_constant(token: str) -> Any:
    raise schema.ValidationError(f"invalid JSON constant: {token}")


def _read_json_input(source: str) -> Any:
    if source == STDIN_SENTINEL:
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            raw_bytes = buf.read(MAX_INPUT_BYTES + 1)
            if len(raw_bytes) > MAX_INPUT_BYTES:
                raise schema.ValidationError(f"stdin payload exceeds {MAX_INPUT_BYTES} bytes")
            try:
                raw = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise schema.ValidationError(f"invalid UTF-8 stdin input: {exc}") from exc
        else:
            raw = sys.stdin.read(MAX_INPUT_BYTES + 1)
            if len(raw.encode("utf-8")) > MAX_INPUT_BYTES:
                raise schema.ValidationError(f"stdin payload exceeds {MAX_INPUT_BYTES} bytes")
    else:
        path = Path(source)
        if not path.exists() or not path.is_file():
            raise schema.ValidationError(f"input file not found: {source}")
        if path.stat().st_size > MAX_INPUT_BYTES:
            raise schema.ValidationError(f"input file exceeds {MAX_INPUT_BYTES} bytes")
        raw = path.read_text(encoding="utf-8")
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise schema.ValidationError(f"invalid JSON input: {exc}") from exc


def _cmd_record(args: argparse.Namespace) -> int:
    payload = _read_json_input(args.input)
    with closing(_open_store(args)) as store:
        result = store.record(payload, jsonl_path=args.jsonl)
    print(json.dumps({"run_id": result["run_id"], "action": result["action"]}, indent=2, allow_nan=False))
    return EXIT_OK


def _cmd_summary(args: argparse.Namespace) -> int:
    with closing(_open_store(args)) as store:
        summary = aggregator.summarize_outcomes(
            store,
            days=args.days,
            host_monthly_usd=args.host_monthly_usd,
            pack=args.pack,
        )
    if args.format == "json":
        print(aggregator.format_json(summary))
    elif args.format == "md":
        print(aggregator.format_markdown(summary))
    elif args.format == "csv":
        sys.stdout.write(aggregator.format_csv(summary))
    elif args.format == "card":
        print(json.dumps(aggregator.format_card(summary), indent=2, allow_nan=False))
    else:
        return _emit_error(f"unsupported format: {args.format}", EXIT_INVALID)
    return EXIT_OK


def _cmd_evidence(args: argparse.Namespace) -> int:
    with closing(_open_store(args)) as store:
        record = store.get_run(args.run_id)
    if record is None:
        return _emit_error(f"run not found: {args.run_id}", EXIT_ERROR)
    packet = evidence.build_evidence_packet(record)
    if args.format == "json":
        print(json.dumps(packet, indent=2, allow_nan=False))
    elif args.format == "md":
        print(evidence.format_evidence_markdown(packet))
    else:
        return _emit_error(f"unsupported format: {args.format}", EXIT_INVALID)
    return EXIT_OK


def _cmd_refinements(args: argparse.Namespace) -> int:
    with closing(_open_store(args)) as store:
        report = refinement.detect_refinements(
            store,
            days=args.days,
            min_runs=args.min_runs,
            max_close_rate=args.max_close_rate,
            max_edit_rate=args.max_edit_rate,
            max_error_rate=args.max_error_rate,
        )
    if args.format == "json":
        print(json.dumps(report, indent=2, allow_nan=False))
    elif args.format == "md":
        print(refinement.format_refinements_markdown(report))
    else:
        return _emit_error(f"unsupported format: {args.format}", EXIT_INVALID)
    return EXIT_OK


def _cmd_import_legacy(args: argparse.Namespace) -> int:
    with closing(_open_store(args)) as store:
        stats = import_legacy_directory(store, args.source_dir, jsonl_path=args.jsonl)
    print(json.dumps(stats, indent=2, allow_nan=False))
    return EXIT_OK


def _cmd_prune(args: argparse.Namespace) -> int:
    with closing(_open_store(args)) as store:
        stats = store.prune_old_runs(
            retention_days=args.retention_days,
            findings_retention_days=args.findings_retention_days,
            batch_size=args.batch_size,
            now_iso=args.now,
        )
        mode = str(args.checkpoint or "").strip().lower()
        if mode and mode != "none":
            stats["checkpoint"] = store.checkpoint(mode=mode.upper())
    print(json.dumps(stats, indent=2, allow_nan=False))
    return EXIT_OK


def _cmd_serve(args: argparse.Namespace) -> int:
    httpd = server.create_server(
        args.db,
        host=args.host,
        port=args.port,
        host_monthly_usd=args.host_monthly_usd,
        jsonl_path=args.jsonl,
        max_workers=args.max_workers,
        auth_token_env=args.auth_token_env,
    )
    legacy_source = getattr(args, "_legacy_source_db", None)
    if legacy_source is not None:
        migrate_legacy_ledger(legacy_source, Path(args.db), httpd.store)
    auth_enabled = bool(httpd.configured_bearer_token())
    bound_host, bound_port = httpd.server_address[:2]
    print(
        json.dumps(
            {
                "status": "listening",
                "host": bound_host,
                "port": bound_port,
                "auth_enabled": auth_enabled,
                "max_workers": httpd.max_workers,
            }
        ),
        file=sys.stderr,
        flush=True,
    )

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, previous)
        httpd.server_close()
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the ledger CLI."""
    parser = argparse.ArgumentParser(
        prog="python3 -m agentic.ledger",
        description="Universal outcome, evidence, and value ledger for kube-agents.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_db_arg(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--db",
            default=None,
            help=(
                "Path to SQLite ledger database (defaults to resolved outcome_ledger.db "
                "beside SESSION_KV_DB_PATH unless AGENTIC_SHARED_DB=1 or AGENTIC_ISOLATE_DBS=0)."
            ),
        )

    p_record = sub.add_parser("record", help="Validate and upsert a kube-agents.outcome/v1 record.")
    _add_db_arg(p_record)
    p_record.add_argument("--input", required=True, help="Path to JSON file, or '-' for stdin.")
    p_record.add_argument("--jsonl", default=None, help="Optional append-only JSONL mirror path.")
    p_record.set_defaults(func=_cmd_record)

    p_summary = sub.add_parser("summary", help="Aggregate rolling-window outcome and value metrics.")
    _add_db_arg(p_summary)
    p_summary.add_argument(
        "--days",
        type=int,
        default=aggregator.DEFAULT_SUMMARY_DAYS,
        help="Rolling window length in days.",
    )
    p_summary.add_argument(
        "--host-monthly-usd",
        type=float,
        default=None,
        help="Estimated monthly host cost prorated across the window (defaults to VALUE_LEDGER_HOST_MONTHLY_USD).",
    )
    p_summary.add_argument(
        "--pack",
        default=None,
        help="Optional capability/pack name to filter the summary.",
    )
    p_summary.add_argument(
        "--format",
        choices=("json", "md", "csv", "card"),
        default="json",
        help="Output format.",
    )
    p_summary.set_defaults(func=_cmd_summary)

    p_evidence = sub.add_parser("evidence", help="Build a CAB/audit-ready evidence packet.")
    _add_db_arg(p_evidence)
    p_evidence.add_argument("--run-id", required=True, help="Run identifier to inspect.")
    p_evidence.add_argument(
        "--format", choices=("json", "md"), default="json", help="Output format."
    )
    p_evidence.set_defaults(func=_cmd_evidence)

    p_ref = sub.add_parser("refinements", help="Detect capabilities needing criteria refinement.")
    _add_db_arg(p_ref)
    p_ref.add_argument(
        "--days",
        type=int,
        default=refinement.DEFAULT_REFINEMENT_DAYS,
        help="Rolling window length in days.",
    )
    p_ref.add_argument(
        "--min-runs",
        type=int,
        default=refinement.DEFAULT_MIN_RUNS,
        help="Minimum runs required before evaluating a capability.",
    )
    p_ref.add_argument(
        "--max-close-rate",
        type=float,
        default=refinement.DEFAULT_MAX_CLOSE_RATE,
        help="Maximum PR close rate before proposing refinement.",
    )
    p_ref.add_argument(
        "--max-edit-rate",
        type=float,
        default=refinement.DEFAULT_MAX_EDIT_RATE,
        help="Maximum human edit rate on merged PRs before proposing refinement.",
    )
    p_ref.add_argument(
        "--max-error-rate",
        type=float,
        default=refinement.DEFAULT_MAX_ERROR_RATE,
        help="Maximum error run rate before proposing refinement.",
    )
    p_ref.add_argument("--format", choices=("json", "md"), default="json", help="Output format.")
    p_ref.set_defaults(func=_cmd_refinements)

    p_import = sub.add_parser(
        "import-legacy", help="Read-only import of legacy audit and post-merge JSON/JSONL records."
    )
    _add_db_arg(p_import)
    p_import.add_argument("--source-dir", required=True, help="Directory to scan read-only.")
    p_import.add_argument("--jsonl", default=None, help="Optional append-only JSONL mirror path.")
    p_import.set_defaults(func=_cmd_import_legacy)

    p_prune = sub.add_parser(
        "prune",
        help="Delete expired raw outcome runs and findings while keeping daily rollups intact.",
    )
    _add_db_arg(p_prune)
    p_prune.add_argument(
        "--retention-days",
        type=int,
        default=DEFAULT_RETENTION_DAYS,
        help="Days of raw outcome_runs rows to retain (default: 90).",
    )
    p_prune.add_argument(
        "--findings-retention-days",
        type=int,
        default=DEFAULT_FINDINGS_RETENTION_DAYS,
        help="Days of raw run_findings rows to retain (default: 30).",
    )
    p_prune.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_PRUNE_BATCH_SIZE,
        help="Maximum rows deleted per transaction batch (default: 2000).",
    )
    p_prune.add_argument(
        "--now",
        default=None,
        help="Optional UTC RFC 3339 reference timestamp for retention cutoffs.",
    )
    p_prune.add_argument(
        "--checkpoint",
        choices=("PASSIVE", "FULL", "RESTART", "TRUNCATE", "none"),
        default="PASSIVE",
        help="SQLite WAL checkpoint mode to run after pruning (default: PASSIVE).",
    )
    p_prune.set_defaults(func=_cmd_prune)

    p_serve = sub.add_parser("serve", help="Run the bounded-concurrency ledger HTTP server.")
    _add_db_arg(p_serve)
    p_serve.add_argument("--host", default=server.DEFAULT_HOST, help="Bind address.")
    p_serve.add_argument("--port", type=int, default=server.DEFAULT_PORT, help="Bind port.")
    p_serve.add_argument(
        "--host-monthly-usd",
        type=float,
        default=aggregator.DEFAULT_HOST_MONTHLY_USD,
        help="Default monthly host cost prorated across summary windows.",
    )
    p_serve.add_argument("--jsonl", default=None, help="Optional append-only JSONL mirror path.")
    p_serve.add_argument(
        "--max-workers",
        type=int,
        default=server.DEFAULT_MAX_WORKERS,
        help="Maximum concurrent worker threads.",
    )
    p_serve.add_argument(
        "--auth-token-env",
        default=server.LEDGER_AUTH_TOKEN_ENV,
        help="Environment variable holding an optional bearer token.",
    )
    p_serve.set_defaults(func=_cmd_serve)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_INVALID
    if hasattr(args, "db") and not (args.db and str(args.db).strip()):
        env_db = os.environ.get("SESSION_KV_DB_PATH", "").strip()
        if not env_db:
            return _emit_error("--db is required when SESSION_KV_DB_PATH is unset", EXIT_INVALID)
        base_path = Path(env_db).resolve()
        resolved = resolve_ledger_db_path(base_path)
        args.db = str(resolved)
        if resolved != base_path:
            args._legacy_source_db = base_path
    if getattr(args, "command", None) == "summary" and args.host_monthly_usd is None:
        args.host_monthly_usd = aggregator.default_host_monthly_usd()
    try:
        return int(args.func(args))
    except (schema.ValidationError, ValueError, OverflowError) as exc:
        return _emit_error(str(exc), EXIT_INVALID)
    except OSError as exc:
        return _emit_error(str(exc), EXIT_ERROR)
