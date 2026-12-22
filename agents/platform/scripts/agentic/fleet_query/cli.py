"""CLI entrypoint for `python3 -m agentic.fleet_query`."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from http import HTTPStatus
from pathlib import Path
from typing import Any

from . import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    EXIT_ERROR,
    EXIT_INVALID_ARGS,
    EXIT_OK,
    EXIT_POLICY_REFUSED,
    JSON_COMPACT_SEPARATORS,
    UTF8_ENCODING,
    FleetQueryError,
    InvalidQueryError,
    PolicyRefusedError,
    sha256_hex,
)
from .analyzer import (
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_TIMEOUT_SECONDS as ANALYZE_DEFAULT_TIMEOUT_SECONDS,
    STATUS_OK,
    STATUS_REFUSED,
    load_code_arg,
    load_input_arg,
    run_analysis,
)
from .cache import DEFAULT_CACHE_TTL_SECONDS
from .gcp import (
    AUTH_MODE_AUTO,
    DEFAULT_GCP_MAX_WORKERS,
    DEFAULT_MAX_PAGES as GCP_DEFAULT_MAX_PAGES,
    METHOD_GET,
    SUPPORTED_AUTH_MODES,
    query_gcp,
)
from .k8s import (
    COMPACT_AUTO_BYTES_THRESHOLD,
    COMPACT_AUTO_CLUSTERS_THRESHOLD,
    DEFAULT_MAX_OUTPUT_BYTES as K8S_DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_MAX_RETRIES as K8S_DEFAULT_MAX_RETRIES,
    DEFAULT_MAX_WORKERS,
    DEFAULT_PAGE_SIZE,
    DEFAULT_TOP,
    query_k8s,
    split_aware_csv,
)
from .knowledge import SUPPORTED_KINDS, query_knowledge
from .pricing import (
    DEFAULT_HOURS_PER_MONTH,
    DEFAULT_MACHINE_FAMILY,
    DEFAULT_MODE,
    DEFAULT_PRICING_CACHE_TTL_SECONDS,
    DEFAULT_REGION,
    DEFAULT_RELEASE_CHANNEL,
    DEFAULT_TIER,
    SUPPORTED_MODES,
    SUPPORTED_RELEASE_CHANNELS,
    SUPPORTED_TIERS,
    estimate_price,
)

CLI_PROG = "python3 -m agentic.fleet_query"
JSON_INDENT = 2
HTTP_OK_MIN = int(HTTPStatus.OK)
HTTP_OK_MAX = int(HTTPStatus.MULTIPLE_CHOICES)


OUTPUT_GUIDANCE = (
    "Output exceeded --max-output-bytes; pass --out <file>, --summary, --count, "
    "--limit, --sample, --shard K/N, or raise --max-output-bytes."
)
SUMMARY_ERRORS_CAP = 50
TRUNCATED_LIST_CAP = 20


def _format_json(payload: Any, *, compact: bool = False) -> str:
    if compact:
        return json.dumps(payload, separators=JSON_COMPACT_SEPARATORS, default=str) + "\n"
    return json.dumps(payload, indent=JSON_INDENT, default=str) + "\n"


def _write_json(payload: Any, stream: Any = None, *, compact: bool = False) -> None:
    target = sys.stdout if stream is None else stream
    target.write(_format_json(payload, compact=compact))


def _trim_aggregates(aggregates: Any, *, cap: int) -> Any:
    if not isinstance(aggregates, dict):
        return aggregates
    trimmed = dict(aggregates)
    for key in ("by_cluster", "by_group"):
        mapping = trimmed.get(key)
        if isinstance(mapping, dict) and len(mapping) > cap:
            items = sorted(mapping.items(), key=lambda kv: (-int(kv[1]), kv[0]))
            trimmed[key] = dict(items[:cap])
            trimmed[f"{key}_total"] = max(int(trimmed.get(f"{key}_total", 0)), len(mapping))
            trimmed[f"{key}_truncated"] = True
    return trimmed


def _build_out_summary(result: dict[str, Any], out_path: str, out_bytes: bytes) -> dict[str, Any]:
    summary: dict[str, Any] = {
        k: v
        for k, v in result.items()
        if k not in ("rows", "receipts")
    }
    if "aggregates" in summary:
        summary["aggregates"] = _trim_aggregates(summary["aggregates"], cap=DEFAULT_TOP)
    errors = summary.get("errors")
    if isinstance(errors, list) and len(errors) > SUMMARY_ERRORS_CAP:
        summary["errors"] = errors[:SUMMARY_ERRORS_CAP]
        summary["errors_total"] = len(errors)
        summary["errors_truncated"] = True
    summary["output_file"] = out_path
    summary["output_bytes"] = len(out_bytes)
    summary["output_sha256"] = sha256_hex(out_bytes)
    return summary


def _emit_k8s_output(
    result: dict[str, Any],
    *,
    compact_flag: bool,
    out_file: str | None,
    max_output_bytes: int,
    stream: Any = None,
) -> None:
    clusters_total = int(result.get("clusters_total", 0)) if isinstance(result, dict) else 0
    if out_file:
        out_path = Path(out_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        full_compact = bool(compact_flag or clusters_total > COMPACT_AUTO_CLUSTERS_THRESHOLD)
        full_bytes = _format_json(result, compact=full_compact).encode(UTF8_ENCODING)
        out_path.write_bytes(full_bytes)
        payload = _build_out_summary(result, str(out_file), full_bytes)
    else:
        payload = result

    compact = bool(compact_flag or out_file or clusters_total > COMPACT_AUTO_CLUSTERS_THRESHOLD)
    text = _format_json(payload, compact=compact)
    encoded_len = len(text.encode(UTF8_ENCODING))
    if not compact and encoded_len > COMPACT_AUTO_BYTES_THRESHOLD:
        compact = True
        text = _format_json(payload, compact=True)
        encoded_len = len(text.encode(UTF8_ENCODING))

    if max_output_bytes > 0 and encoded_len > max_output_bytes and isinstance(payload, dict):
        trimmed = dict(payload)
        trimmed.pop("rows", None)
        trimmed["output_truncated"] = True
        trimmed["max_output_bytes"] = max_output_bytes
        trimmed["output_guidance"] = OUTPUT_GUIDANCE
        text = _format_json(trimmed, compact=True)
        if len(text.encode(UTF8_ENCODING)) > max_output_bytes:
            if "receipts" in trimmed:
                trimmed.pop("receipts", None)
                trimmed["receipts_omitted"] = True
            if "aggregates" in trimmed:
                trimmed["aggregates"] = _trim_aggregates(trimmed["aggregates"], cap=TRUNCATED_LIST_CAP)
            for list_key in ("errors", "clusters_excluded", "deferred_clusters"):
                val = trimmed.get(list_key)
                if isinstance(val, list) and len(val) > TRUNCATED_LIST_CAP:
                    trimmed[list_key] = val[:TRUNCATED_LIST_CAP]
                    trimmed[f"{list_key}_total"] = len(val)
                    trimmed[f"{list_key}_truncated"] = True
            text = _format_json(trimmed, compact=True)
        if len(text.encode(UTF8_ENCODING)) > max_output_bytes:
            minimal = {
                "schema": trimmed.get("schema", ""),
                "resource": trimmed.get("resource", ""),
                "clusters_total": trimmed.get("clusters_total", 0),
                "clusters_succeeded": trimmed.get("clusters_succeeded", 0),
                "clusters_failed": trimmed.get("clusters_failed", 0),
                "clusters_deferred": trimmed.get("clusters_deferred", 0),
                "items_matched": trimmed.get("items_matched", 0),
                "receipt_summary": trimmed.get("receipt_summary", {}),
                "next_cursor": trimmed.get("next_cursor", ""),
                "output_truncated": True,
                "max_output_bytes": max_output_bytes,
                "output_guidance": OUTPUT_GUIDANCE,
            }
            if out_file:
                minimal["output_file"] = str(out_file)
                minimal["output_sha256"] = trimmed.get("output_sha256", "")
            text = _format_json(minimal, compact=True)

    target = sys.stdout if stream is None else stream
    target.write(text)


def _split_csv_flags(values: Sequence[str] | None) -> list[str]:
    return split_aware_csv(values)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=CLI_PROG,
        description="Read-only fleet query and sense layer (kube-agents.fleet-query/v1).",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # k8s
    p_k8s = sub.add_parser("k8s", help="Paginated read-only Kubernetes scatter-gather query.")
    p_k8s.add_argument("--resource", required=True, help="Plural resource name, shortname, or /api(s)/ raw path.")
    p_k8s.add_argument("--group", default=None, help="Explicit API group (empty string for core).")
    p_k8s.add_argument("--version", default=None, help="Explicit API version (e.g. v1).")
    p_k8s.add_argument("--clusters", action="append", default=None, help="CSV or repeatable project/location/cluster.")
    p_k8s.add_argument("--contexts", action="append", default=None, help="CSV or repeatable kubeconfig context.")
    p_k8s.add_argument("--clusters-file", default=None, help="File of cluster contexts/specs, JSON, .json.gz, or '-'.")
    p_k8s.add_argument("--scope-file", default=None, help="Resolved scope JSON file (defaults to env when set).")
    p_k8s.add_argument("--clusters-matching", action="append", default=None, help="CSV or repeatable glob pattern.")
    p_k8s.add_argument("--cohort", default="", help="Comma-separated key=value filter (e.g. project=foo,region=us-central1).")
    p_k8s.add_argument("--shard", default="", help="Deterministic 0-indexed hash shard K/N (0 <= K < N).")
    p_k8s.add_argument("--cursor", default="", help="Resume cursor (last sorted context returned).")
    p_k8s.add_argument("--page-clusters", type=int, default=0, help="Maximum clusters to query per page (0 = all).")
    p_k8s.add_argument("--exclude", action="append", default=None, help="CSV or repeatable cluster/context to exclude.")
    p_k8s.add_argument("--namespace", default=None, help="Namespace for namespaced resources.")
    p_k8s.add_argument("--label-selector", default=None, help="Kubernetes labelSelector expression.")
    p_k8s.add_argument("--field-selector", default=None, help="Kubernetes fieldSelector expression.")
    p_k8s.add_argument("--resource-version", default=None, help="Optional resourceVersion (e.g. 0 for watch cache).")
    p_k8s.add_argument("--fields", action="append", default=None, help="CSV or repeatable alias=dot.path projections.")
    p_k8s.add_argument("--where", action="append", default=None, help="Repeatable filter predicate (AND-ed).")
    p_k8s.add_argument("--group-by", default=None, help="Field alias or dot-path for aggregate counts.")
    p_k8s.add_argument("--limit", type=int, default=None, help="Maximum projected rows to return.")
    p_k8s.add_argument("--sample", type=int, default=None, help="Deterministic balanced sample of N rows across clusters.")
    p_k8s.add_argument("--top", type=int, default=None, help="Cap by_cluster/by_group entries (default 50 with --summary).")
    p_k8s.add_argument("--summary", action="store_true", help="Omit rows and raw receipts; show top nonzero aggregates.")
    p_k8s.add_argument("--count", action="store_true", help="Implies --summary; return totals and by_group only.")
    p_k8s.add_argument("--only-nonzero", action="store_true", help="Omit zero-count entries from by_cluster.")
    p_k8s.add_argument("--compact", action="store_true", help="Emit single-line compact JSON (auto for >20 clusters or >16 KiB).")
    p_k8s.add_argument("--out", default=None, help="Write full JSON output to file and print compact summary to stdout.")
    p_k8s.add_argument("--receipts-out", default=None, help="Write full command receipts JSON array to file.")
    p_k8s.add_argument(
        "--max-output-bytes",
        type=int,
        default=K8S_DEFAULT_MAX_OUTPUT_BYTES,
        help="Maximum stdout JSON bytes before omitting rows (0 = unlimited).",
    )
    p_k8s.add_argument("--include-receipts", action="store_true", help="Include raw receipts[] even with --summary or >100 receipts.")
    p_k8s.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE, help="Kubernetes API pagination limit.")
    p_k8s.add_argument(
        "--max-workers",
        type=int,
        default=DEFAULT_MAX_WORKERS,
        help="Bounded cluster concurrency (0 = auto via broker_admission or 8).",
    )
    p_k8s.add_argument("--timeout", type=float, default=DEFAULT_SUBPROCESS_TIMEOUT_SECONDS, help="Per-cluster timeout (s).")
    p_k8s.add_argument(
        "--total-timeout",
        type=float,
        default=None,
        help="Fleet-wide wall-clock timeout in seconds (default 120s when >50 clusters, 0 = none).",
    )
    p_k8s.add_argument("--max-retries", type=int, default=K8S_DEFAULT_MAX_RETRIES, help="Retries on 429/503/410 per page.")
    p_k8s.add_argument("--cache-dir", default=None, help="Optional TTL cache directory.")
    p_k8s.add_argument("--cache-ttl", type=float, default=DEFAULT_CACHE_TTL_SECONDS, help="Cache TTL in seconds.")

    # gcp
    p_gcp = sub.add_parser("gcp", help="Allowlisted read-only Google Cloud REST query.")
    p_gcp.add_argument("--path", required=True, help="Target <host>/<path>[?<query>] without scheme (supports {project}).")
    p_gcp.add_argument("--method", default=METHOD_GET, help="HTTP method (GET or allowlisted POST).")
    p_gcp.add_argument("--body-file", default=None, help="JSON request body file for allowlisted POST.")
    p_gcp.add_argument("--project", default=None, help="Quota/billing project header (x-goog-user-project) for ADC.")
    p_gcp.add_argument("--projects", action="append", default=None, help="CSV or repeatable project IDs for concurrent fan-out.")
    p_gcp.add_argument("--projects-file", default=None, help="File of project IDs (newline, JSON list, or '-').")
    p_gcp.add_argument("--paginate", action="store_true", help="Follow nextPageToken across pages.")
    p_gcp.add_argument("--max-pages", type=int, default=GCP_DEFAULT_MAX_PAGES, help="Max pages when --paginate is set.")
    p_gcp.add_argument("--max-items", type=int, default=None, help="Max items to merge when --paginate is set.")
    p_gcp.add_argument("--max-workers", type=int, default=DEFAULT_GCP_MAX_WORKERS, help="Concurrent workers for --projects.")
    p_gcp.add_argument("--auth-mode", default=AUTH_MODE_AUTO, choices=SUPPORTED_AUTH_MODES, help="Auth mode.")
    p_gcp.add_argument("--timeout", type=float, default=DEFAULT_HTTP_TIMEOUT_SECONDS, help="HTTP timeout (s).")
    p_gcp.add_argument("--cache-dir", default=None, help="Optional TTL cache directory.")
    p_gcp.add_argument("--cache-ttl", type=float, default=DEFAULT_CACHE_TTL_SECONDS, help="Cache TTL in seconds.")

    # analyze
    p_an = sub.add_parser("analyze", help="AST-restricted, isolated subprocess Python analysis over JSON.")
    p_an.add_argument("--code", required=True, help="Python snippet or @path/to/script.py.")
    p_an.add_argument("--input", required=True, help="JSON input file or '-' for stdin.")
    p_an.add_argument("--timeout", type=float, default=ANALYZE_DEFAULT_TIMEOUT_SECONDS, help="Wall timeout (s).")
    p_an.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_OUTPUT_BYTES, help="Max output/result bytes.")

    # price
    p_pr = sub.add_parser("price", help="Estimate hourly and monthly USD GKE compute pricing.")
    p_pr.add_argument("--cpu-cores", required=True, type=float, help="Requested vCPU cores.")
    p_pr.add_argument("--memory-gib", required=True, type=float, help="Requested memory in GiB.")
    p_pr.add_argument("--region", default=DEFAULT_REGION, help="GCP region.")
    p_pr.add_argument("--mode", default=DEFAULT_MODE, choices=SUPPORTED_MODES, help="GKE mode.")
    p_pr.add_argument("--tier", default=DEFAULT_TIER, choices=SUPPORTED_TIERS, help="Pricing tier.")
    p_pr.add_argument("--machine-family", default=DEFAULT_MACHINE_FAMILY, help="Standard VM family (e.g. e2, n2).")
    p_pr.add_argument(
        "--release-channel",
        default=DEFAULT_RELEASE_CHANNEL,
        choices=SUPPORTED_RELEASE_CHANNELS,
        help="GKE release channel (extended adds surcharge).",
    )
    p_pr.add_argument("--clusters", type=int, default=1, help="Cluster count for management/extended fees.")
    p_pr.add_argument("--include-management-fee", action="store_true", help="Include Standard cluster management fee.")
    p_pr.add_argument("--hours-per-month", type=float, default=DEFAULT_HOURS_PER_MONTH, help="Hours per month.")
    p_pr.add_argument("--skus-json", default="", help="Optional Cloud Billing SKU catalog JSON fixture.")
    p_pr.add_argument("--offline", action="store_true", help="Skip live broker catalog query.")
    p_pr.add_argument("--require-live", action="store_true", help="Require live broker catalog query.")
    p_pr.add_argument("--cache-dir", default=None, help="Optional TTL cache directory.")
    p_pr.add_argument(
        "--cache-ttl",
        type=float,
        default=DEFAULT_PRICING_CACHE_TTL_SECONDS,
        help="Cache TTL in seconds.",
    )

    # knowledge
    p_kn = sub.add_parser("knowledge", help="Cached read-only metadata parser for bulletins, OpenVEX, TF, and CRDs.")
    p_kn.add_argument("--kind", required=True, choices=SUPPORTED_KINDS, help="Metadata kind.")
    p_kn.add_argument("--query", default=None, help="CVE, term, or CRD name filter.")
    p_kn.add_argument("--input", dest="input_file", default=None, help="Local input file for offline reading.")
    p_kn.add_argument("--url", default=None, help="Allowlisted HTTPS URL for bulletin/openvex fetch.")
    p_kn.add_argument("--context", default=None, help="Kubeconfig context for crd-schema reads.")
    p_kn.add_argument("--crd", default=None, help="Explicit CRD name for crd-schema reads.")
    p_kn.add_argument("--timeout", type=float, default=DEFAULT_HTTP_TIMEOUT_SECONDS, help="Fetch timeout (s).")
    p_kn.add_argument("--cache-dir", default=None, help="Optional TTL cache directory.")
    p_kn.add_argument("--cache-ttl", type=float, default=DEFAULT_CACHE_TTL_SECONDS, help="Cache TTL in seconds.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the fleet_query CLI and return its process exit code."""
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int):
            return code
        return EXIT_INVALID_ARGS

    try:
        if args.subcommand == "k8s":
            if args.max_output_bytes < 0:
                raise InvalidQueryError("--max-output-bytes must be >= 0")
            result = query_k8s(
                resource=args.resource,
                group=args.group,
                version=args.version,
                clusters=_split_csv_flags(args.clusters),
                contexts=_split_csv_flags(args.contexts),
                clusters_file=args.clusters_file,
                scope_file=args.scope_file,
                clusters_matching=_split_csv_flags(args.clusters_matching),
                cohort=args.cohort,
                shard=args.shard,
                cursor=args.cursor,
                page_clusters=args.page_clusters,
                exclude=_split_csv_flags(args.exclude),
                namespace=args.namespace,
                label_selector=args.label_selector,
                field_selector=args.field_selector,
                resource_version=args.resource_version,
                fields=args.fields,
                where=args.where,
                group_by=args.group_by,
                limit=args.limit,
                sample=args.sample,
                top=args.top,
                summary=args.summary,
                count=args.count,
                only_nonzero=args.only_nonzero,
                include_receipts=bool(args.include_receipts or args.out),
                receipts_out=args.receipts_out,
                page_size=args.page_size,
                max_workers=args.max_workers,
                timeout_seconds=args.timeout,
                total_timeout_seconds=args.total_timeout,
                auto_total_timeout=args.total_timeout is None,
                max_retries=args.max_retries,
                cache_dir=args.cache_dir,
                cache_ttl=args.cache_ttl,
            )
            _emit_k8s_output(
                result,
                compact_flag=args.compact,
                out_file=args.out,
                max_output_bytes=args.max_output_bytes,
            )
            if result.get("clusters_total", 0) > 0 and result.get("clusters_succeeded", 0) == 0:
                return EXIT_ERROR
            return EXIT_OK

        if args.subcommand == "gcp":
            projects_list = _split_csv_flags(args.projects) if args.projects is not None else None
            result = query_gcp(
                path=args.path,
                method=args.method,
                body_file=args.body_file,
                project=args.project,
                projects=projects_list,
                projects_file=args.projects_file,
                paginate=args.paginate,
                max_pages=args.max_pages,
                max_items=args.max_items,
                max_workers=args.max_workers,
                auth_mode=args.auth_mode,
                timeout_seconds=args.timeout,
                cache_dir=args.cache_dir,
                cache_ttl=args.cache_ttl,
            )
            _write_json(result)
            status = int(result.get("status_code", 0))
            return EXIT_OK if HTTP_OK_MIN <= status < HTTP_OK_MAX else EXIT_ERROR

        if args.subcommand == "analyze":
            source = load_code_arg(args.code)
            data = load_input_arg(args.input)
            result = run_analysis(
                code=source,
                data=data,
                timeout_seconds=args.timeout,
                max_bytes=args.max_bytes,
            )
            _write_json(result)
            status = result["status"]
            if status == STATUS_OK:
                return EXIT_OK
            if status == STATUS_REFUSED:
                return EXIT_POLICY_REFUSED
            return EXIT_ERROR

        if args.subcommand == "price":
            result = estimate_price(
                cpu_cores=args.cpu_cores,
                memory_gib=args.memory_gib,
                region=args.region,
                mode=args.mode,
                tier=args.tier,
                machine_family=args.machine_family,
                release_channel=args.release_channel,
                clusters=args.clusters,
                include_management_fee=args.include_management_fee,
                hours_per_month=args.hours_per_month,
                skus_json=args.skus_json,
                offline=args.offline,
                require_live=args.require_live,
                cache_dir=args.cache_dir,
                cache_ttl=args.cache_ttl,
            )
            _write_json(result)
            return EXIT_OK

        if args.subcommand == "knowledge":
            result = query_knowledge(
                kind=args.kind,
                query=args.query,
                input_file=args.input_file,
                url=args.url,
                context=args.context,
                crd=args.crd,
                cache_dir=args.cache_dir,
                cache_ttl=args.cache_ttl,
                timeout_seconds=args.timeout,
            )
            _write_json(result)
            return EXIT_OK

        raise InvalidQueryError(f"Unknown subcommand: {args.subcommand}")
    except PolicyRefusedError as exc:
        if exc.payload is not None:
            _write_json(exc.payload)
        else:
            _write_json({"status": "refused", "rule_id": exc.rule_id, "error": str(exc)})
        return EXIT_POLICY_REFUSED
    except InvalidQueryError as exc:
        _write_json({"status": "invalid", "error": str(exc)}, stream=sys.stderr)
        return EXIT_INVALID_ARGS
    except FleetQueryError as exc:
        if exc.payload is not None:
            _write_json(exc.payload)
        else:
            _write_json({"status": "error", "error": str(exc)}, stream=sys.stderr)
        return EXIT_ERROR
