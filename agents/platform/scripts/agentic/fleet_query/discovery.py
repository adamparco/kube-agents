"""Read-only discovery and exclusion filtering for target Kubernetes clusters."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import fnmatch
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import time
from typing import Any

from . import (
    DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    EXIT_OK,
    MILLISECONDS_PER_SECOND,
    UTF8_ENCODING,
    CommandReceipt,
    FleetQueryError,
    InvalidQueryError,
    PolicyRefusedError,
    sha256_hex,
    truncate_text,
)
from .cache import DEFAULT_CACHE_TTL_SECONDS, FileTTLCache

KUBECTL_BIN = "kubectl"
GCLOUD_BIN = "gcloud"
KUBECTL_GET_CONTEXTS_ARGS = ("config", "get-contexts", "-o", "name")
GCLOUD_LIST_CLUSTERS_ARGS = ("container", "clusters", "list", "--format=json")
GCLOUD_DEFAULT_LIMIT = 500
GCLOUD_MIN_LIMIT = 1
GCLOUD_MAX_LIMIT = 5000
GKE_CONTEXT_PREFIX = "gke"
GKE_CONTEXT_SEPARATOR = "_"
GKE_CONTEXT_PART_COUNT = 4
CLUSTER_SPEC_SEPARATOR = "/"
CLUSTER_SPEC_PART_COUNT = 3
GKE_COMPONENT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*\Z")
CONTEXT_NAME_PATTERN = re.compile(r"^[^\s\x00-\x1f\x7f]+\Z")
ZONE_SUFFIX_PATTERN = re.compile(r"-[a-z]\Z")
SHARD_PATTERN = re.compile(r"^([0-9]+)/([0-9]+)\Z")
TIMEOUT_EXIT_CODE = 124
STDIN_SENTINEL = "-"
GZIP_MAGIC = b"\x1f\x8b"
MAX_CLUSTERS_FILE_BYTES = 16 * 1024 * 1024
DEFAULT_DISCOVERY_WORKERS = 8
MAX_DISCOVERY_WORKERS = 32
CACHE_NAMESPACE_GCLOUD_CLUSTERS = "gcloud-clusters"
RESOLVED_SCOPE_FILE_ENV = "KUBEAGENTS_RESOLVED_SCOPE_FILE"
SCOPE_CLUSTERS_FILE_ENV = "KUBEAGENTS_SCOPE_CLUSTERS_FILE"
RESOLVED_SCOPE_VERSION = 1
RESOLVED_SCOPE_STATE_OK = "ok"
RESOLVED_SCOPE_OUTCOME_API_DISABLED = "api-disabled"
RULE_SCOPE_REQUIRED = "fleet-query.scope-required"
CURSOR_INCLUSIVE_PREFIX = "include:"
_SCOPE_ENV_LOCK = threading.Lock()

CommandRunner = Callable[[Sequence[str], float], tuple[int, bytes, bytes, int]]


@dataclass(frozen=True)
class ClusterTarget:
    """Resolved cluster target mapped to a kubeconfig context name."""

    name: str
    context: str
    project: str = ""
    location: str = ""
    cluster: str = ""
    labels: tuple[tuple[str, str], ...] = ()

    @property
    def canonical_ref(self) -> str:
        if self.project and self.location and self.cluster:
            return CLUSTER_SPEC_SEPARATOR.join((self.project, self.location, self.cluster))
        return self.context


def run_subprocess(argv: Sequence[str], timeout_seconds: float) -> tuple[int, bytes, bytes, int]:
    """Run *argv* with captured stdout/stderr and a wall-clock timeout."""
    started = time.monotonic()
    try:
        completed = subprocess.run(
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
            check=False,
        )
        duration_ms = int(round((time.monotonic() - started) * MILLISECONDS_PER_SECOND))
        return completed.returncode, completed.stdout, completed.stderr, duration_ms
    except subprocess.TimeoutExpired as exc:
        duration_ms = int(round((time.monotonic() - started) * MILLISECONDS_PER_SECOND))
        stdout = exc.stdout if isinstance(exc.stdout, bytes) else (exc.stdout or "").encode(UTF8_ENCODING)
        stderr = f"command timed out after {timeout_seconds}s".encode(UTF8_ENCODING)
        return TIMEOUT_EXIT_CODE, stdout, stderr, duration_ms
    except OSError as exc:
        duration_ms = int(round((time.monotonic() - started) * MILLISECONDS_PER_SECOND))
        return 1, b"", str(exc).encode(UTF8_ENCODING), duration_ms


def _validate_gke_component(value: str, label: str) -> str:
    if not GKE_COMPONENT_PATTERN.fullmatch(value):
        raise InvalidQueryError(f"Invalid {label} {value!r}: must match {GKE_COMPONENT_PATTERN.pattern}")
    return value


def parse_cluster_spec(spec: str) -> ClusterTarget:
    """Parse `project/location/cluster` into a `ClusterTarget` mapped to `gke_<p>_<l>_<c>`."""
    cleaned = spec.strip()
    parts = cleaned.split(CLUSTER_SPEC_SEPARATOR)
    if len(parts) != CLUSTER_SPEC_PART_COUNT:
        raise InvalidQueryError(f"Invalid cluster spec {spec!r}: expected project/location/cluster")
    project = _validate_gke_component(parts[0], "project")
    location = _validate_gke_component(parts[1], "location")
    cluster = _validate_gke_component(parts[2], "cluster")
    context = GKE_CONTEXT_SEPARATOR.join((GKE_CONTEXT_PREFIX, project, location, cluster))
    return ClusterTarget(name=cleaned, context=context, project=project, location=location, cluster=cluster)


def parse_context_name(context: str) -> ClusterTarget:
    """Build a `ClusterTarget` from a kubeconfig context name."""
    cleaned = context.strip()
    if not cleaned or not CONTEXT_NAME_PATTERN.fullmatch(cleaned):
        raise InvalidQueryError(f"Invalid kubeconfig context name {context!r}")
    parts = cleaned.split(GKE_CONTEXT_SEPARATOR)
    if (
        len(parts) == GKE_CONTEXT_PART_COUNT
        and parts[0] == GKE_CONTEXT_PREFIX
        and all(GKE_COMPONENT_PATTERN.fullmatch(part) for part in parts[1:])
    ):
        project, location, cluster = parts[1], parts[2], parts[3]
        return ClusterTarget(name=cleaned, context=cleaned, project=project, location=location, cluster=cluster)
    return ClusterTarget(name=cleaned, context=cleaned)


def _normalize_exclude_set(excludes: Sequence[str] | None) -> set[str]:
    normalized: set[str] = set()
    if not excludes:
        return normalized
    for raw in excludes:
        entry = raw.strip()
        if not entry:
            continue
        normalized.add(entry)
        parts = entry.split(CLUSTER_SPEC_SEPARATOR)
        if len(parts) == CLUSTER_SPEC_PART_COUNT and all(GKE_COMPONENT_PATTERN.fullmatch(p) for p in parts):
            normalized.add(GKE_CONTEXT_SEPARATOR.join((GKE_CONTEXT_PREFIX, parts[0], parts[1], parts[2])))
    return normalized


def is_excluded(target: ClusterTarget, exclude_set: set[str]) -> bool:
    """Return True if *target* matches any entry in *exclude_set*."""
    if not exclude_set:
        return False
    candidates = {target.context, target.name, target.canonical_ref}
    if target.cluster:
        candidates.add(target.cluster)
    return bool(candidates & exclude_set)


def discover_kubeconfig_contexts(
    *,
    timeout_seconds: float = DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    runner: CommandRunner = run_subprocess,
) -> tuple[list[ClusterTarget], CommandReceipt]:
    """List available kubeconfig contexts using `kubectl config get-contexts -o name`."""
    argv = [KUBECTL_BIN, *KUBECTL_GET_CONTEXTS_ARGS]
    exit_code, stdout, stderr, duration_ms = runner(argv, timeout_seconds)
    receipt = CommandReceipt(
        command=shlex.join(argv),
        exit_code=exit_code,
        stdout_sha256=sha256_hex(stdout),
        duration_ms=duration_ms,
    )
    if exit_code != EXIT_OK:
        raise FleetQueryError(
            f"Failed to list kubeconfig contexts (exit {exit_code}): "
            f"{truncate_text(stderr.decode(UTF8_ENCODING, errors='replace'))}"
        )
    targets: list[ClusterTarget] = []
    for line in stdout.decode(UTF8_ENCODING, errors="replace").splitlines():
        name = line.strip()
        if name:
            targets.append(parse_context_name(name))
    return targets, receipt


def discover_gcloud_clusters(
    *,
    project: str | None = None,
    limit: int = GCLOUD_DEFAULT_LIMIT,
    exclude: Sequence[str] | None = None,
    timeout_seconds: float = DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    runner: CommandRunner = run_subprocess,
) -> tuple[list[ClusterTarget], list[str], CommandReceipt]:
    """Discover GKE clusters via read-only bounded `gcloud container clusters list`."""
    if limit < GCLOUD_MIN_LIMIT or limit > GCLOUD_MAX_LIMIT:
        raise InvalidQueryError(f"limit must be between {GCLOUD_MIN_LIMIT} and {GCLOUD_MAX_LIMIT}")
    argv = [GCLOUD_BIN, *GCLOUD_LIST_CLUSTERS_ARGS, f"--limit={limit}"]
    if project:
        _validate_gke_component(project.strip(), "project")
        argv.append(f"--project={project.strip()}")
    exit_code, stdout, stderr, duration_ms = runner(argv, timeout_seconds)
    receipt = CommandReceipt(
        command=shlex.join(argv),
        exit_code=exit_code,
        stdout_sha256=sha256_hex(stdout),
        duration_ms=duration_ms,
    )
    if exit_code != EXIT_OK:
        raise FleetQueryError(
            f"Failed to list GKE clusters via gcloud (exit {exit_code}): "
            f"{truncate_text(stderr.decode(UTF8_ENCODING, errors='replace'))}"
        )
    try:
        items: Any = json.loads(stdout.decode(UTF8_ENCODING) or "[]")
    except ValueError as exc:
        raise FleetQueryError(f"Invalid JSON from gcloud container clusters list: {exc}") from exc
    if not isinstance(items, list):
        raise FleetQueryError("Expected JSON list from gcloud container clusters list")

    exclude_set = _normalize_exclude_set(exclude)
    included: list[ClusterTarget] = []
    excluded: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        location = str(item.get("location") or item.get("zone") or "").strip()
        resolved_project = (project or "").strip()
        if not resolved_project:
            self_link = str(item.get("selfLink", ""))
            match = re.search(r"/projects/([^/]+)/", self_link)
            if match:
                resolved_project = match.group(1)
        if not (resolved_project and location and name):
            continue
        target = parse_cluster_spec(CLUSTER_SPEC_SEPARATOR.join((resolved_project, location, name)))
        if is_excluded(target, exclude_set):
            excluded.append(target.canonical_ref)
        else:
            included.append(target)
    return included, excluded, receipt


def _dedupe_targets(candidates: Sequence[ClusterTarget]) -> list[ClusterTarget]:
    seen: set[str] = set()
    unique: list[ClusterTarget] = []
    for target in candidates:
        if target.context not in seen:
            seen.add(target.context)
            unique.append(target)
    return unique


def _normalize_labels(raw: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, Mapping):
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in raw.items() if v is not None))


def _parse_target_string(raw: str) -> ClusterTarget:
    cleaned = raw.strip()
    if cleaned.count(CLUSTER_SPEC_SEPARATOR) == CLUSTER_SPEC_PART_COUNT - 1:
        parts = cleaned.split(CLUSTER_SPEC_SEPARATOR)
        if all(GKE_COMPONENT_PATTERN.fullmatch(part) for part in parts):
            return parse_cluster_spec(cleaned)
    return parse_context_name(cleaned)


def _parse_target_entry(entry: Any) -> ClusterTarget:
    if isinstance(entry, str):
        cleaned = entry.strip()
        if not cleaned:
            raise InvalidQueryError("Empty cluster entry in clusters file")
        return _parse_target_string(cleaned)
    if isinstance(entry, Mapping):
        labels_map: dict[str, str] = {}
        for key in ("resourceLabels", "labels"):
            raw_labels = entry.get(key)
            if isinstance(raw_labels, Mapping):
                for lk, lv in raw_labels.items():
                    if lv is not None:
                        labels_map[str(lk)] = str(lv)
        labels = tuple(sorted(labels_map.items()))
        ctx = entry.get("context")
        if isinstance(ctx, str) and ctx.strip():
            base = parse_context_name(ctx.strip())
            project = str(entry.get("project") or entry.get("projectId") or base.project).strip()
            location = str(entry.get("location") or entry.get("zone") or base.location).strip()
            cluster = str(entry.get("cluster") or entry.get("clusterName") or base.cluster).strip()
            name = str(entry.get("name") or base.name).strip()
            return ClusterTarget(
                name=name,
                context=base.context,
                project=project,
                location=location,
                cluster=cluster,
                labels=labels,
            )
        project = str(entry.get("project") or entry.get("projectId") or "").strip()
        location = str(entry.get("location") or entry.get("zone") or "").strip()
        cluster = str(entry.get("cluster") or entry.get("clusterName") or entry.get("name") or "").strip()
        if project and location and cluster:
            base = parse_cluster_spec(CLUSTER_SPEC_SEPARATOR.join((project, location, cluster)))
            return ClusterTarget(
                name=base.name,
                context=base.context,
                project=base.project,
                location=base.location,
                cluster=base.cluster,
                labels=labels,
            )
        name_only = entry.get("name")
        if isinstance(name_only, str) and name_only.strip():
            base = _parse_target_string(name_only.strip())
            return ClusterTarget(
                name=base.name,
                context=base.context,
                project=base.project,
                location=base.location,
                cluster=base.cluster,
                labels=labels,
            )
    raise InvalidQueryError(f"Unsupported cluster entry in clusters file: {entry!r}")


def _is_project_clusters_entry(value: Any) -> bool:
    return isinstance(value, Mapping) and isinstance(value.get("clusters"), list)


def _parse_clusters_map(clusters_map: Mapping[str, Any]) -> list[ClusterTarget]:
    targets: list[ClusterTarget] = []
    for project in sorted(clusters_map):
        entry = clusters_map[project]
        if isinstance(entry, Mapping):
            pairs = entry.get("clusters")
        elif isinstance(entry, list):
            pairs = entry
        else:
            continue
        if not isinstance(pairs, list):
            continue
        proj_str = str(project).strip()
        for pair in pairs:
            if isinstance(pair, (list, tuple)) and len(pair) == 2 and all(isinstance(v, str) and v.strip() for v in pair):
                location, name = pair[0].strip(), pair[1].strip()
                targets.append(parse_cluster_spec(CLUSTER_SPEC_SEPARATOR.join((proj_str, location, name))))
            elif isinstance(pair, (str, Mapping)):
                targets.append(_parse_target_entry(pair))
    return targets


def _read_clusters_bytes(path: str) -> bytes:
    cleaned = path.strip()
    if cleaned == STDIN_SENTINEL:
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            raw = buf.read(MAX_CLUSTERS_FILE_BYTES + 1)
        else:
            raw = sys.stdin.read(MAX_CLUSTERS_FILE_BYTES + 1).encode(UTF8_ENCODING)
    else:
        file_path = Path(cleaned)
        if not file_path.is_file():
            raise InvalidQueryError(f"Clusters file not found: {path}")
        try:
            size = file_path.stat().st_size
        except OSError as exc:
            raise InvalidQueryError(f"Unable to read clusters file {path!r}: {exc}") from exc
        if size > MAX_CLUSTERS_FILE_BYTES:
            raise InvalidQueryError(f"Clusters file exceeds {MAX_CLUSTERS_FILE_BYTES} bytes")
        try:
            with file_path.open("rb") as handle:
                raw = handle.read(MAX_CLUSTERS_FILE_BYTES + 1)
        except OSError as exc:
            raise InvalidQueryError(f"Unable to read clusters file {path!r}: {exc}") from exc
    if len(raw) > MAX_CLUSTERS_FILE_BYTES:
        raise InvalidQueryError(f"Clusters file exceeds {MAX_CLUSTERS_FILE_BYTES} bytes")
    if cleaned.endswith(".gz") or raw.startswith(GZIP_MAGIC):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                inflated = stream.read(MAX_CLUSTERS_FILE_BYTES + 1)
        except (OSError, EOFError, ValueError) as exc:
            raise InvalidQueryError(f"Invalid gzip clusters file {path!r}: {exc}") from exc
        if len(inflated) > MAX_CLUSTERS_FILE_BYTES:
            raise InvalidQueryError(f"Decompressed clusters file exceeds {MAX_CLUSTERS_FILE_BYTES} bytes")
        return inflated
    return raw


def _is_resolved_scope_document(parsed: Mapping[str, Any]) -> bool:
    """Return True when *parsed* matches the `resolved-scope.json` manifest schema."""
    if "clustersRef" in parsed or "excludedProjects" in parsed or "memberHash" in parsed:
        return True
    if "resolvedAt" in parsed and "state" in parsed and "projects" in parsed:
        return True
    return parsed.get("v") == RESOLVED_SCOPE_VERSION and "state" in parsed and isinstance(parsed.get("projects"), list)


def _read_bounded_file_bytes(path: str, *, label: str = "file") -> bytes:
    cleaned = path.strip()
    file_path = Path(cleaned)
    if not file_path.is_file():
        raise InvalidQueryError(f"{label} not found: {path}")
    try:
        if file_path.stat().st_size > MAX_CLUSTERS_FILE_BYTES:
            raise InvalidQueryError(f"{label} exceeds {MAX_CLUSTERS_FILE_BYTES} bytes")
        with file_path.open("rb") as handle:
            raw = handle.read(MAX_CLUSTERS_FILE_BYTES + 1)
    except OSError as exc:
        raise InvalidQueryError(f"Unable to read {label} {path!r}: {exc}") from exc
    if len(raw) > MAX_CLUSTERS_FILE_BYTES:
        raise InvalidQueryError(f"{label} exceeds {MAX_CLUSTERS_FILE_BYTES} bytes")
    return raw


def _read_verified_listing_map(document: Mapping[str, Any], listing_path: str) -> dict[str, Any] | None:
    """Read and verify the gzip JSON cluster listing referenced by `document['clustersRef']`.

    Matches `fleet_scope_targets._listing_map`: verifies `resolvedAt` and the SHA-256
    digest of the raw compressed bytes before inflating up to `MAX_CLUSTERS_FILE_BYTES`.
    Returns None when there is no usable matching listing (never falls back to an
    unverified file or stale inline `clusters` map).
    """
    ref = document.get("clustersRef")
    resolved_at = document.get("resolvedAt")
    digest = ref.get("sha256") if isinstance(ref, Mapping) else None
    if (
        not listing_path
        or not isinstance(ref, Mapping)
        or not isinstance(resolved_at, str)
        or not resolved_at
        or ref.get("resolvedAt") != resolved_at
        or not isinstance(digest, str)
        or not digest
    ):
        return None
    try:
        raw = _read_bounded_file_bytes(listing_path, label="scope cluster listing")
    except InvalidQueryError as exc:
        print(f"scope cluster listings at {listing_path}: {exc}; members read unread", file=sys.stderr)
        return None
    if hashlib.sha256(raw).hexdigest() != digest:
        print(
            f"scope cluster listings at {listing_path} is not the resolved scope's "
            "(digest mismatch); the members' clusters read unread",
            file=sys.stderr,
        )
        return None
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            inflated = stream.read(MAX_CLUSTERS_FILE_BYTES + 1)
        if len(inflated) > MAX_CLUSTERS_FILE_BYTES:
            print(
                f"scope cluster listings at {listing_path} inflates past its bound; "
                "the members' clusters read unread",
                file=sys.stderr,
            )
            return None
        parsed = json.loads(inflated.decode(UTF8_ENCODING))
    except (OSError, ValueError, EOFError) as exc:
        print(
            f"scope cluster listings at {listing_path} is not valid gzip JSON ({exc}); "
            "the members' clusters read unread",
            file=sys.stderr,
        )
        return None
    return parsed if isinstance(parsed, dict) else None


def _targets_from_resolved_scope_doc(
    document: Mapping[str, Any],
    *,
    clusters_file: str | None = None,
) -> list[ClusterTarget]:
    """Extract `ClusterTarget`s from an upstream `resolved-scope.json` v1 document."""
    if (
        document.get("v") != RESOLVED_SCOPE_VERSION
        or document.get("state") != RESOLVED_SCOPE_STATE_OK
        or not isinstance(document.get("projects"), list)
    ):
        return []
    excluded_projects = {
        p for p in (document.get("excludedProjects") or []) if isinstance(p, str)
    }
    listing_path = (clusters_file or "").strip() or os.environ.get(SCOPE_CLUSTERS_FILE_ENV, "").strip()
    listing_map = _read_verified_listing_map(document, listing_path)
    if not listing_map:
        return []

    rows = [
        row
        for row in document["projects"]
        if isinstance(row, Mapping) and isinstance(row.get("id"), str) and row["id"]
    ]
    targets: list[ClusterTarget] = []
    seen_projects: set[str] = set()
    for row in sorted(rows, key=lambda r: str(r["id"])):
        project = str(row["id"])
        if project in seen_projects or project in excluded_projects:
            continue
        seen_projects.add(project)
        if row.get("outcome") == RESOLVED_SCOPE_OUTCOME_API_DISABLED:
            continue
        entry = listing_map.get(project)
        if not isinstance(entry, Mapping) or not isinstance(entry.get("at"), str):
            continue
        pairs = entry.get("clusters")
        if not isinstance(pairs, list) or not all(
            isinstance(p, list) and len(p) == 2 and all(isinstance(v, str) and v for v in p)
            for p in pairs
        ):
            continue
        for location, name in sorted(pairs):
            targets.append(parse_cluster_spec(CLUSTER_SPEC_SEPARATOR.join((project, location, name))))
    return _dedupe_targets(targets)


def load_clusters_file(path: str) -> list[ClusterTarget]:
    """Load cluster targets from a newline-delimited file, JSON list, `scope-clusters.json.gz`, or `-` stdin."""
    raw = _read_clusters_bytes(path)
    try:
        text = raw.decode(UTF8_ENCODING)
    except UnicodeDecodeError as exc:
        raise InvalidQueryError(f"Clusters file {path!r} is not valid UTF-8: {exc}") from exc
    stripped = text.strip()
    if not stripped:
        return []
    if stripped.startswith("[") or stripped.startswith("{"):
        try:
            parsed: Any = json.loads(stripped)
        except ValueError as exc:
            raise InvalidQueryError(f"Invalid JSON in clusters file {path!r}: {exc}") from exc
        targets: list[ClusterTarget] = []
        if isinstance(parsed, list):
            for entry in parsed:
                targets.append(_parse_target_entry(entry))
            return _dedupe_targets(targets)
        if isinstance(parsed, Mapping):
            if _is_resolved_scope_document(parsed):
                return _targets_from_resolved_scope_doc(parsed)
            clusters_val = parsed.get("clusters")
            if isinstance(clusters_val, list):
                for entry in clusters_val:
                    targets.append(_parse_target_entry(entry))
                return _dedupe_targets(targets)
            if isinstance(clusters_val, Mapping) and not _is_project_clusters_entry(clusters_val):
                return _dedupe_targets(_parse_clusters_map(clusters_val))
            return _dedupe_targets(_parse_clusters_map(parsed))
        raise InvalidQueryError(f"Unsupported JSON root in clusters file {path!r}")

    targets = []
    for line in text.splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        targets.append(_parse_target_string(item))
    return _dedupe_targets(targets)


def discover_scope_targets(
    scope_file: str | None = None,
    clusters_file: str | None = None,
    *,
    agent_home: str | os.PathLike[str] | None = None,
    management_project: str | None = None,
) -> list[ClusterTarget]:
    """Discover cluster targets from the resolved scope, reusing `fleet_scope_targets.list_scope_clusters` when importable."""
    resolved_env = os.environ.get(RESOLVED_SCOPE_FILE_ENV, "").strip()
    effective_scope = str(scope_file).strip() if scope_file else resolved_env
    effective_clusters = str(clusters_file).strip() if clusters_file else ""

    if effective_clusters and not effective_scope:
        return load_clusters_file(effective_clusters)

    try:
        # Optional gateway-pod-only helper (not baked into the shell sandbox,
        # which has no agent-pod PVC and uses standalone load_clusters_file).
        import importlib
        fleet_scope_targets = importlib.import_module("fleet_scope_targets")
    except ImportError:
        fleet_scope_targets = None

    if fleet_scope_targets is not None and (effective_scope or not effective_clusters):
        scope_err_cls = getattr(fleet_scope_targets, "ScopeRenderUnreadable", ())
        with _SCOPE_ENV_LOCK:
            prev_scope = os.environ.get(RESOLVED_SCOPE_FILE_ENV)
            prev_clusters = os.environ.get(SCOPE_CLUSTERS_FILE_ENV)
            try:
                if scope_file is not None:
                    os.environ[RESOLVED_SCOPE_FILE_ENV] = effective_scope
                if clusters_file is not None:
                    os.environ[SCOPE_CLUSTERS_FILE_ENV] = effective_clusters
                scope = fleet_scope_targets.list_scope_clusters(
                    agent_home=agent_home,
                    management_project=management_project,
                )
            except scope_err_cls as exc:
                # Fail closed on ScopeRequired / ScopeRenderUnreadable (profile workers).
                raise PolicyRefusedError(str(exc), rule_id=RULE_SCOPE_REQUIRED) from exc
            except (ImportError, OSError):
                scope = None
            finally:
                if scope_file is not None:
                    if prev_scope is None:
                        os.environ.pop(RESOLVED_SCOPE_FILE_ENV, None)
                    else:
                        os.environ[RESOLVED_SCOPE_FILE_ENV] = prev_scope
                if clusters_file is not None:
                    if prev_clusters is None:
                        os.environ.pop(SCOPE_CLUSTERS_FILE_ENV, None)
                    else:
                        os.environ[SCOPE_CLUSTERS_FILE_ENV] = prev_clusters
        if scope is not None:
            found: list[ClusterTarget] = []
            for proj_entry in scope.projects:
                if proj_entry.status == fleet_scope_targets.STATUS_LISTED and proj_entry.clusters:
                    for project, location, cluster in proj_entry.clusters:
                        found.append(parse_cluster_spec(CLUSTER_SPEC_SEPARATOR.join((project, location, cluster))))
            if found or effective_scope or not effective_clusters:
                # Do not bypass resolved-scope digest/exclusion checks with raw load_clusters_file.
                if (
                    not found
                    and effective_clusters
                    and scope.source != getattr(fleet_scope_targets, "SOURCE_RESOLVED_SCOPE", "resolved-scope")
                    and Path(effective_clusters).is_file()
                ):
                    return load_clusters_file(effective_clusters)
                return _dedupe_targets(found)

    fallback_targets: list[ClusterTarget] = []
    if effective_scope and Path(effective_scope).is_file():
        raw_scope = _read_clusters_bytes(effective_scope)
        try:
            parsed_scope = json.loads(raw_scope.decode(UTF8_ENCODING))
        except (ValueError, UnicodeDecodeError):
            parsed_scope = None
        if isinstance(parsed_scope, Mapping) and _is_resolved_scope_document(parsed_scope):
            return _targets_from_resolved_scope_doc(parsed_scope, clusters_file=effective_clusters or None)
        fallback_targets.extend(load_clusters_file(effective_scope))
    if effective_clusters:
        fallback_targets.extend(load_clusters_file(effective_clusters))
    else:
        env_clusters = os.environ.get(SCOPE_CLUSTERS_FILE_ENV, "").strip()
        if env_clusters and not fallback_targets and Path(env_clusters).is_file():
            fallback_targets.extend(load_clusters_file(env_clusters))
    return _dedupe_targets(fallback_targets)


def _target_matches_cohort(target: ClusterTarget, clauses: Sequence[tuple[str, str]]) -> bool:
    label_dict: dict[str, str] | None = None
    for key, pattern in clauses:
        if key == "project":
            if not target.project or not fnmatch.fnmatchcase(target.project, pattern):
                return False
        elif key == "location":
            if not target.location or not fnmatch.fnmatchcase(target.location, pattern):
                return False
        elif key == "region":
            if not target.location:
                return False
            region = ZONE_SUFFIX_PATTERN.sub("", target.location)
            if not (fnmatch.fnmatchcase(target.location, pattern) or fnmatch.fnmatchcase(region, pattern)):
                return False
        elif key == "cluster":
            if not target.cluster or not fnmatch.fnmatchcase(target.cluster, pattern):
                return False
        elif key == "name":
            cands = (target.name, target.cluster)
            if not any(c and fnmatch.fnmatchcase(c, pattern) for c in cands):
                return False
        elif key == "context":
            if not fnmatch.fnmatchcase(target.context, pattern):
                return False
        else:
            label_key = key[6:] if key.startswith("label.") else (key[7:] if key.startswith("labels.") else key)
            if label_dict is None:
                label_dict = dict(target.labels)
            val = label_dict.get(label_key)
            if val is None or not fnmatch.fnmatchcase(val, pattern):
                return False
    return True


def filter_targets(
    targets: Sequence[ClusterTarget],
    *,
    clusters_matching: Sequence[str] = (),
    cohort: str = "",
) -> list[ClusterTarget]:
    """Filter *targets* by glob patterns and/or comma-separated `key=value` cohort expressions."""
    patterns = [p.strip() for p in clusters_matching if isinstance(p, str) and p.strip()]
    clauses: list[tuple[str, str]] = []
    if cohort and cohort.strip():
        for raw_clause in cohort.split(","):
            piece = raw_clause.strip()
            if not piece:
                continue
            if "=" not in piece:
                raise InvalidQueryError(f"Invalid cohort filter {piece!r}: expected key=value")
            key, val = piece.split("=", 1)
            key = key.strip()
            val = val.strip()
            if not key or not val:
                raise InvalidQueryError(f"Invalid cohort filter {piece!r}: expected key=value")
            clauses.append((key, val))

    if not patterns and not clauses:
        return list(targets)

    result: list[ClusterTarget] = []
    for target in targets:
        if patterns:
            candidates = (target.context, target.name, target.canonical_ref, target.cluster)
            if not any(cand and fnmatch.fnmatchcase(cand, pat) for pat in patterns for cand in candidates):
                continue
        if clauses and not _target_matches_cohort(target, clauses):
            continue
        result.append(target)
    return result


def shard_targets(targets: Sequence[ClusterTarget], shard: str) -> list[ClusterTarget]:
    """Return the deterministic `K/N` (`0 <= K < N`) SHA-256 hash shard of *targets*."""
    cleaned = (shard or "").strip()
    if not cleaned:
        return list(targets)
    match = SHARD_PATTERN.fullmatch(cleaned)
    if match is None:
        raise InvalidQueryError(f"Invalid shard {shard!r}: expected K/N with 0 <= K < N")
    index = int(match.group(1))
    total = int(match.group(2))
    if total < 1 or index < 0 or index >= total:
        raise InvalidQueryError(f"Invalid shard {shard!r}: expected K/N with 0 <= K < N")
    return [
        target
        for target in targets
        if int(sha256_hex(target.context.encode(UTF8_ENCODING)), 16) % total == index
    ]


def paginate_targets(
    targets: Sequence[ClusterTarget],
    *,
    cursor: str = "",
    page_clusters: int = 0,
    cursor_inclusive: bool = False,
) -> tuple[list[ClusterTarget], str]:
    """Return a contiguous `(slice, next_cursor)` page over *targets* sorted by context."""
    if page_clusters < 0:
        raise InvalidQueryError("--page-clusters must be >= 0")
    sorted_targets = sorted(targets, key=lambda t: t.context)
    cleaned_cursor = (cursor or "").strip()
    inclusive = bool(cursor_inclusive)
    if cleaned_cursor.startswith(CURSOR_INCLUSIVE_PREFIX):
        cleaned_cursor = cleaned_cursor[len(CURSOR_INCLUSIVE_PREFIX) :]
        inclusive = True
    if cleaned_cursor:
        contexts = [t.context for t in sorted_targets]
        start = bisect_left(contexts, cleaned_cursor) if inclusive else bisect_right(contexts, cleaned_cursor)
        remaining = sorted_targets[start:]
    else:
        remaining = sorted_targets
    if page_clusters == 0:
        return remaining, ""
    page = remaining[:page_clusters]
    next_cursor = page[-1].context if len(remaining) > page_clusters else ""
    return page, next_cursor


def discover_projects_clusters(
    projects: Sequence[str],
    *,
    limit: int = GCLOUD_DEFAULT_LIMIT,
    exclude: Sequence[str] | None = None,
    max_workers: int = DEFAULT_DISCOVERY_WORKERS,
    timeout_seconds: float = DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    cache_dir: str | Path | None = None,
    cache_ttl: float = DEFAULT_CACHE_TTL_SECONDS,
    runner: CommandRunner = run_subprocess,
) -> tuple[list[ClusterTarget], list[str], list[CommandReceipt], list[dict[str, str]]]:
    """Discover GKE clusters across multiple *projects* with bounded concurrency and per-project caching."""
    if max_workers < 1:
        raise InvalidQueryError("max_workers must be >= 1")
    seen_projects: set[str] = set()
    ordered_projects: list[str] = []
    for raw_proj in projects:
        cleaned = raw_proj.strip()
        if not cleaned or cleaned in seen_projects:
            continue
        _validate_gke_component(cleaned, "project")
        seen_projects.add(cleaned)
        ordered_projects.append(cleaned)

    cache = FileTTLCache(cache_dir, default_ttl_seconds=cache_ttl)
    per_project: dict[str, tuple[list[ClusterTarget], CommandReceipt | None, str]] = {}
    to_fetch: list[str] = []

    for proj in ordered_projects:
        if cache.enabled:
            ckey = cache.make_key(CACHE_NAMESPACE_GCLOUD_CLUSTERS, {"project": proj, "limit": limit})
            hit, cached = cache.get(ckey)
            if hit and isinstance(cached, list):
                restored: list[ClusterTarget] = []
                valid = True
                for item in cached:
                    if isinstance(item, Mapping) and isinstance(item.get("context"), str):
                        restored.append(
                            ClusterTarget(
                                name=str(item.get("name") or item["context"]),
                                context=item["context"],
                                project=str(item.get("project") or ""),
                                location=str(item.get("location") or ""),
                                cluster=str(item.get("cluster") or ""),
                                labels=_normalize_labels(item.get("labels")),
                            )
                        )
                    else:
                        valid = False
                        break
                if valid:
                    per_project[proj] = (restored, None, "")
                    continue
        to_fetch.append(proj)

    def _fetch_one(proj: str) -> tuple[str, list[ClusterTarget], CommandReceipt | None, str]:
        try:
            inc, _exc, rec = discover_gcloud_clusters(
                project=proj,
                limit=limit,
                exclude=None,
                timeout_seconds=timeout_seconds,
                runner=runner,
            )
            if cache.enabled:
                ckey = cache.make_key(CACHE_NAMESPACE_GCLOUD_CLUSTERS, {"project": proj, "limit": limit})
                cache.set(
                    ckey,
                    [
                        {
                            "name": t.name,
                            "context": t.context,
                            "project": t.project,
                            "location": t.location,
                            "cluster": t.cluster,
                            "labels": dict(t.labels),
                        }
                        for t in inc
                    ],
                )
            return proj, inc, rec, ""
        except FleetQueryError as exc:
            return proj, [], None, str(exc)

    if to_fetch:
        workers = max(1, min(max_workers, MAX_DISCOVERY_WORKERS, len(to_fetch)))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(_fetch_one, proj) for proj in to_fetch]
            for future in as_completed(futures):
                proj, inc, rec, err = future.result()
                per_project[proj] = (inc, rec, err)

    candidates: list[ClusterTarget] = []
    receipts: list[CommandReceipt] = []
    errors: list[dict[str, str]] = []
    for proj in ordered_projects:
        inc, rec, err = per_project[proj]
        if rec is not None:
            receipts.append(rec)
        if err:
            errors.append({"project": proj, "error": err})
        else:
            candidates.extend(inc)

    unique = sorted(_dedupe_targets(candidates), key=lambda t: t.context)
    exclude_set = _normalize_exclude_set(exclude)
    included: list[ClusterTarget] = []
    excluded: list[str] = []
    for target in unique:
        if is_excluded(target, exclude_set):
            excluded.append(target.canonical_ref)
        else:
            included.append(target)
    return included, excluded, receipts, errors


def resolve_targets(
    *,
    clusters: Sequence[str] | None = None,
    contexts: Sequence[str] | None = None,
    clusters_file: str | None = None,
    scope_file: str | None = None,
    use_scope: bool = False,
    exclude: Sequence[str] | None = None,
    timeout_seconds: float = DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    runner: CommandRunner = run_subprocess,
) -> tuple[list[ClusterTarget], list[str], list[CommandReceipt]]:
    """Resolve explicit cluster/context/file/scope targets or discover kubeconfig contexts, honoring exclusions."""
    receipts: list[CommandReceipt] = []
    candidates: list[ClusterTarget] = []
    if clusters or contexts or clusters_file:
        if clusters_file:
            candidates.extend(load_clusters_file(clusters_file))
        for spec in clusters or ():
            if spec.strip():
                candidates.append(parse_cluster_spec(spec))
        for ctx in contexts or ():
            if ctx.strip():
                candidates.append(parse_context_name(ctx))
    elif scope_file or use_scope or os.environ.get(RESOLVED_SCOPE_FILE_ENV, "").strip():
        candidates.extend(discover_scope_targets(scope_file=scope_file))
    else:
        discovered, receipt = discover_kubeconfig_contexts(timeout_seconds=timeout_seconds, runner=runner)
        candidates.extend(discovered)
        receipts.append(receipt)

    unique = _dedupe_targets(candidates)

    exclude_set = _normalize_exclude_set(exclude)
    included: list[ClusterTarget] = []
    excluded: list[str] = []
    for target in unique:
        if is_excluded(target, exclude_set):
            excluded.append(target.context)
        else:
            included.append(target)
    return included, excluded, receipts
