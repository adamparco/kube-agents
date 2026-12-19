"""Read-only discovery and exclusion filtering for target Kubernetes clusters."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from . import (
    DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    EXIT_OK,
    MILLISECONDS_PER_SECOND,
    UTF8_ENCODING,
    CommandReceipt,
    FleetQueryError,
    InvalidQueryError,
    sha256_hex,
    truncate_text,
)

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
TIMEOUT_EXIT_CODE = 124

CommandRunner = Callable[[Sequence[str], float], tuple[int, bytes, bytes, int]]


@dataclass(frozen=True)
class ClusterTarget:
    """Resolved cluster target mapped to a kubeconfig context name."""

    name: str
    context: str
    project: str = ""
    location: str = ""
    cluster: str = ""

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


def resolve_targets(
    *,
    clusters: Sequence[str] | None = None,
    contexts: Sequence[str] | None = None,
    exclude: Sequence[str] | None = None,
    timeout_seconds: float = DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    runner: CommandRunner = run_subprocess,
) -> tuple[list[ClusterTarget], list[str], list[CommandReceipt]]:
    """Resolve explicit cluster/context targets or discover kubeconfig contexts, honoring exclusions."""
    receipts: list[CommandReceipt] = []
    candidates: list[ClusterTarget] = []
    if clusters or contexts:
        for spec in clusters or ():
            if spec.strip():
                candidates.append(parse_cluster_spec(spec))
        for ctx in contexts or ():
            if ctx.strip():
                candidates.append(parse_context_name(ctx))
    else:
        discovered, receipt = discover_kubeconfig_contexts(timeout_seconds=timeout_seconds, runner=runner)
        candidates.extend(discovered)
        receipts.append(receipt)

    seen: set[str] = set()
    unique: list[ClusterTarget] = []
    for target in candidates:
        if target.context not in seen:
            seen.add(target.context)
            unique.append(target)

    exclude_set = _normalize_exclude_set(exclude)
    included: list[ClusterTarget] = []
    excluded: list[str] = []
    for target in unique:
        if is_excluded(target, exclude_set):
            excluded.append(target.context)
        else:
            included.append(target)
    return included, excluded, receipts
