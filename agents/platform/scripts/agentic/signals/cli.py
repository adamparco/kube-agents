"""CLI entrypoint for the universal signal and flight-recorder fabric."""

from __future__ import annotations

import argparse
import json
import signal as os_signal
import sys
import threading
from pathlib import Path
from typing import Any, TextIO

from agentic.signals.adapters import AdapterError, list_adapters
from agentic.signals.recorder import (
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    SnapshotError,
    capture_snapshot,
    list_snapshots,
)
from agentic.signals.routing import load_routing_config
from agentic.signals.schema import (
    DEFAULT_DELIVERY_MODE,
    DEFAULT_TRIGGER_PROFILE,
    EXIT_INVALID_INPUT,
    EXIT_OK,
    EXIT_RUNTIME_ERROR,
    VALID_DELIVERY_MODES,
)
from agentic.signals.server import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    ServerConfigError,
    SignalProcessor,
    create_server,
    format_ingest_response,
    load_server_config,
)
from agentic.signals.storm import DEFAULT_BUDGET_PER_HOUR, StormConfig, StormController

STDIN_SENTINEL = "-"
MAX_PORT = 65535
JSON_INDENT = 2
PROG_NAME = "python3 -m agentic.signals"
FAN_OUT_CHOICES = ("fan_out", "group")


def _write_json(stream: TextIO, payload: Any) -> None:
    json.dump(payload, stream, indent=JSON_INDENT, sort_keys=False)
    stream.write("\n")


def _read_json_input(path_arg: str, stdin: TextIO) -> Any:
    if path_arg == STDIN_SENTINEL:
        raw_text = stdin.read()
    else:
        file_path = Path(path_arg)
        if not file_path.is_file():
            raise ValueError(f"input file not found: {path_arg}")
        raw_text = file_path.read_text(encoding="utf-8")
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON input: {exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser implementing the P1 CLI contract."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME,
        description="Universal signal normalization, storm control, and flight-recorder snapshot CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ingest_p = sub.add_parser("ingest", help="Normalize and evaluate a signal payload.")
    ingest_p.add_argument("--adapter", required=True, help="Adapter name or YAML path.")
    ingest_p.add_argument("--source", required=True, help="Sender DNS-1123 source label.")
    ingest_p.add_argument("--input", required=True, help="JSON input file path or '-' for stdin.")
    ingest_p.add_argument("--state-dir", default="", help="Directory for persisted storm state.")
    ingest_p.add_argument("--repo-dir", default="", help="Repo directory for CODEOWNERS routing.")
    ingest_p.add_argument("--snapshot-dir", default="", help="Directory to store captured snapshots.")
    ingest_p.add_argument(
        "--capture-live",
        action="store_true",
        help="Capture a read-only snapshot on dispatch decisions.",
    )
    ingest_p.add_argument(
        "--budget-per-hour",
        type=int,
        default=DEFAULT_BUDGET_PER_HOUR,
        help="Per-source hourly dispatch cap (0 disables).",
    )
    ingest_p.add_argument(
        "--platform-only",
        action="store_true",
        help="Filter out non-platform app workload noise.",
    )
    ingest_p.add_argument("--context", default="", help="Optional kubectl context for snapshots.")
    ingest_p.add_argument("--routing", default="", help="Optional routing YAML file path.")
    ingest_p.add_argument(
        "--fan-out-mode",
        choices=FAN_OUT_CHOICES,
        default=None,
        help="Override array fan-out mode (fan_out or group).",
    )
    ingest_p.add_argument(
        "--profile", default=DEFAULT_TRIGGER_PROFILE, help="Target A2A trigger profile."
    )
    ingest_p.add_argument(
        "--delivery-mode",
        choices=sorted(VALID_DELIVERY_MODES),
        default=DEFAULT_DELIVERY_MODE,
        help="A2A trigger delivery mode.",
    )
    ingest_p.add_argument("--adapters-dir", default="", help="Extra adapter YAML directory.")
    ingest_p.add_argument("--snapshots-dir", default="", help="Extra snapshot YAML directory.")

    snap_p = sub.add_parser("snapshot", help="Run a zero-LLM bounded read-only snapshot.")
    snap_p.add_argument("--spec", required=True, help="Snapshot spec name or YAML path.")
    snap_p.add_argument("--target-json", required=True, help="JSON object describing the target.")
    snap_p.add_argument("--context", default="", help="Optional kubectl context.")
    snap_p.add_argument("--output", default="", help="Optional output file path.")
    snap_p.add_argument("--signal-id", default="", help="Optional signal_id to stamp.")
    snap_p.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="Per-command timeout in seconds.",
    )
    snap_p.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_OUTPUT_BYTES,
        help="Maximum stdout bytes retained per command.",
    )
    snap_p.add_argument("--snapshots-dir", default="", help="Extra snapshot YAML directory.")

    la_p = sub.add_parser("list-adapters", help="List available declarative signal adapters.")
    la_p.add_argument("--adapters-dir", default="", help="Extra adapter YAML directory.")

    ls_p = sub.add_parser("list-snapshots", help="List available declarative snapshot specs.")
    ls_p.add_argument("--snapshots-dir", default="", help="Extra snapshot YAML directory.")

    serve_p = sub.add_parser("serve", help="Run the bounded-concurrency HTTP signal receiver.")
    serve_p.add_argument("--host", default=DEFAULT_HOST, help="Bind host address.")
    serve_p.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind TCP port.")
    serve_p.add_argument("--config", required=True, help="Receiver YAML config file.")
    serve_p.add_argument("--state-dir", default="", help="Directory for persisted storm state.")

    return parser


def _cmd_ingest(args: argparse.Namespace, stdin: TextIO, stdout: TextIO, stderr: TextIO) -> int:
    if args.budget_per_hour < 0:
        stderr.write("error: --budget-per-hour must be non-negative\n")
        return EXIT_INVALID_INPUT
    try:
        payload = _read_json_input(args.input, stdin)
    except ValueError as exc:
        stderr.write(f"error: {exc}\n")
        return EXIT_INVALID_INPUT

    routing_cfg: dict[str, Any] = {}
    if args.routing:
        routing_path = Path(args.routing)
        if not routing_path.is_file():
            stderr.write(f"error: routing file not found: {args.routing}\n")
            return EXIT_INVALID_INPUT
        routing_cfg = load_routing_config(routing_path)

    adapters_dirs = [Path(args.adapters_dir)] if args.adapters_dir else []
    snapshots_dirs = [Path(args.snapshots_dir)] if args.snapshots_dir else []
    storm = StormController(
        state_dir=args.state_dir or None,
        config=StormConfig(
            budget_per_hour=args.budget_per_hour,
            platform_only=bool(args.platform_only),
        ),
    )
    try:
        processor = SignalProcessor(
            storm,
            repo_dir=args.repo_dir or None,
            routing_config=routing_cfg,
            snapshot_dir=args.snapshot_dir or None,
            adapters_dirs=adapters_dirs,
            snapshots_dirs=snapshots_dirs,
            default_profile=args.profile,
            default_delivery_mode=args.delivery_mode,
            default_context=args.context,
        )
        results, dropped_count = processor.process_payload_with_meta(
            adapter_name=args.adapter,
            source=args.source,
            payload=payload,
            capture_live=bool(args.capture_live),
            budget_per_hour=args.budget_per_hour,
            platform_only=bool(args.platform_only),
            fan_out_mode=args.fan_out_mode,
            context=args.context,
        )
    except (AdapterError, SnapshotError, ValueError) as exc:
        stderr.write(f"error: {exc}\n")
        return EXIT_INVALID_INPUT
    except OSError as exc:
        stderr.write(f"error: {exc}\n")
        return EXIT_RUNTIME_ERROR
    finally:
        storm.close()

    _write_json(stdout, format_ingest_response(results, dropped_count=dropped_count))
    return EXIT_OK


def _cmd_snapshot(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    try:
        target = json.loads(args.target_json)
    except json.JSONDecodeError as exc:
        stderr.write(f"error: invalid --target-json: {exc}\n")
        return EXIT_INVALID_INPUT
    if not isinstance(target, dict):
        stderr.write("error: --target-json must decode to a JSON object\n")
        return EXIT_INVALID_INPUT
    snapshots_dirs = [Path(args.snapshots_dir)] if args.snapshots_dir else []
    try:
        snapshot = capture_snapshot(
            args.spec,
            target,
            signal_id=args.signal_id,
            context=args.context,
            timeout_seconds=args.timeout,
            max_output_bytes=args.max_bytes,
            output_path=args.output or None,
            extra_dirs=snapshots_dirs,
        )
    except (SnapshotError, ValueError) as exc:
        stderr.write(f"error: {exc}\n")
        return EXIT_INVALID_INPUT
    except OSError as exc:
        stderr.write(f"error: {exc}\n")
        return EXIT_RUNTIME_ERROR
    _write_json(stdout, snapshot)
    return EXIT_OK


def _cmd_list_adapters(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    extra = [Path(args.adapters_dir)] if args.adapters_dir else []
    try:
        adapters = list_adapters(extra_dirs=extra)
    except AdapterError as exc:
        stderr.write(f"error: {exc}\n")
        return EXIT_INVALID_INPUT
    _write_json(stdout, adapters)
    return EXIT_OK


def _cmd_list_snapshots(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    extra = [Path(args.snapshots_dir)] if args.snapshots_dir else []
    try:
        snapshots = list_snapshots(extra_dirs=extra)
    except SnapshotError as exc:
        stderr.write(f"error: {exc}\n")
        return EXIT_INVALID_INPUT
    _write_json(stdout, snapshots)
    return EXIT_OK


def _cmd_serve(args: argparse.Namespace, stderr: TextIO) -> int:
    if args.port < 0 or args.port > MAX_PORT:
        stderr.write(f"error: --port must be between 0 and {MAX_PORT}\n")
        return EXIT_INVALID_INPUT
    try:
        config = load_server_config(args.config)
        server = create_server(
            config,
            state_dir=args.state_dir or None,
            host=args.host,
            port=args.port,
        )
    except (ServerConfigError, AdapterError, ValueError) as exc:
        stderr.write(f"error: {exc}\n")
        return EXIT_INVALID_INPUT
    except OSError as exc:
        stderr.write(f"error: {exc}\n")
        return EXIT_RUNTIME_ERROR

    def _stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt()

    if threading.current_thread() is threading.main_thread():
        os_signal.signal(os_signal.SIGTERM, _stop)
    bound_host, bound_port = server.server_address[:2]
    stderr.write(f"signals-server: listening on http://{bound_host}:{bound_port}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return EXIT_OK


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the signals CLI and return a contract exit code (0, 1, or 2)."""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_INVALID_INPUT
        return code

    if args.command == "ingest":
        return _cmd_ingest(args, in_stream, out_stream, err_stream)
    if args.command == "snapshot":
        return _cmd_snapshot(args, out_stream, err_stream)
    if args.command == "list-adapters":
        return _cmd_list_adapters(args, out_stream, err_stream)
    if args.command == "list-snapshots":
        return _cmd_list_snapshots(args, out_stream, err_stream)
    if args.command == "serve":
        return _cmd_serve(args, err_stream)
    return EXIT_INVALID_INPUT
