"""CLI entrypoint for `python3 -m agentic.fleet_query`."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from http import HTTPStatus
from typing import Any

from . import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    EXIT_ERROR,
    EXIT_INVALID_ARGS,
    EXIT_OK,
    EXIT_POLICY_REFUSED,
    FleetQueryError,
    InvalidQueryError,
    PolicyRefusedError,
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
from .gcp import AUTH_MODE_AUTO, METHOD_GET, SUPPORTED_AUTH_MODES, query_gcp
from .k8s import DEFAULT_MAX_WORKERS, DEFAULT_PAGE_SIZE, query_k8s, split_aware_csv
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


def _write_json(payload: Any, stream: Any = None) -> None:
    target = sys.stdout if stream is None else stream
    target.write(json.dumps(payload, indent=JSON_INDENT, default=str) + "\n")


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
    p_k8s.add_argument("--exclude", action="append", default=None, help="CSV or repeatable cluster/context to exclude.")
    p_k8s.add_argument("--namespace", default=None, help="Namespace for namespaced resources.")
    p_k8s.add_argument("--label-selector", default=None, help="Kubernetes labelSelector expression.")
    p_k8s.add_argument("--fields", action="append", default=None, help="CSV or repeatable alias=dot.path projections.")
    p_k8s.add_argument("--where", action="append", default=None, help="Repeatable filter predicate (AND-ed).")
    p_k8s.add_argument("--group-by", default=None, help="Field alias or dot-path for aggregate counts.")
    p_k8s.add_argument("--limit", type=int, default=None, help="Maximum projected rows to return.")
    p_k8s.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE, help="Kubernetes API pagination limit.")
    p_k8s.add_argument("--max-workers", type=int, default=DEFAULT_MAX_WORKERS, help="Bounded cluster concurrency.")
    p_k8s.add_argument("--timeout", type=float, default=DEFAULT_SUBPROCESS_TIMEOUT_SECONDS, help="Per-cluster timeout (s).")
    p_k8s.add_argument("--cache-dir", default=None, help="Optional TTL cache directory.")
    p_k8s.add_argument("--cache-ttl", type=float, default=DEFAULT_CACHE_TTL_SECONDS, help="Cache TTL in seconds.")

    # gcp
    p_gcp = sub.add_parser("gcp", help="Allowlisted read-only Google Cloud REST query.")
    p_gcp.add_argument("--path", required=True, help="Target <host>/<path>[?<query>] without scheme.")
    p_gcp.add_argument("--method", default=METHOD_GET, help="HTTP method (GET or allowlisted POST).")
    p_gcp.add_argument("--body-file", default=None, help="JSON request body file for allowlisted POST.")
    p_gcp.add_argument("--project", default=None, help="Quota/billing project header (x-goog-user-project) for ADC.")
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
            result = query_k8s(
                resource=args.resource,
                group=args.group,
                version=args.version,
                clusters=_split_csv_flags(args.clusters),
                contexts=_split_csv_flags(args.contexts),
                exclude=_split_csv_flags(args.exclude),
                namespace=args.namespace,
                label_selector=args.label_selector,
                fields=args.fields,
                where=args.where,
                group_by=args.group_by,
                limit=args.limit,
                page_size=args.page_size,
                max_workers=args.max_workers,
                timeout_seconds=args.timeout,
                cache_dir=args.cache_dir,
                cache_ttl=args.cache_ttl,
            )
            _write_json(result)
            if result["clusters_total"] > 0 and result["clusters_succeeded"] == 0:
                return EXIT_ERROR
            return EXIT_OK

        if args.subcommand == "gcp":
            result = query_gcp(
                path=args.path,
                method=args.method,
                body_file=args.body_file,
                project=args.project,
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
