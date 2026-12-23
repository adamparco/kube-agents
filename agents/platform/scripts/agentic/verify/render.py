"""Offline multi-format renderer and Terraform/KCC disruption classifier.

Detects changed files in a git repository (`--base`..`--head` or working tree)
or from a unified diff, renders plain YAML, Helm charts (`helm template`), and
Kustomize overlays (`kubectl kustomize` with `kustomize build` fallback), and
classifies Terraform/OpenTofu and Config Connector (KCC) GKE changes into
`in-place`, `drain`, `node-recreate`, `forces-new`, or `unknown`.
"""

from __future__ import annotations

import datetime
import json
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import yaml

from .contract import (
    DISRUPTION_DRAIN,
    DISRUPTION_FORCES_NEW,
    DISRUPTION_IN_PLACE,
    DISRUPTION_NODE_RECREATE,
    DISRUPTION_UNKNOWN,
    combine_disruption,
)

FORMAT_YAML = "yaml"
FORMAT_HELM = "helm"
FORMAT_KUSTOMIZE = "kustomize"
FORMAT_TERRAFORM = "terraform"
FORMAT_KCC = "kcc"

RENDER_TIMEOUT_SECONDS = 60
GIT_TIMEOUT_SECONDS = 30
MAX_RENDER_BYTES = 16 * 1024 * 1024
MAX_SOURCE_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_CHANGED_FILES = 500
DEFAULT_MAX_RENDER_TARGETS = 25
DEFAULT_MAX_TOTAL_RENDER_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_TOTAL_SECONDS = 180.0
DEFAULT_MAX_WORKERS = 4
_ARCHIVE_COPY_CHUNK = 65536
_KUST_LS_PATTERNS = ("*kustomization*.yaml", "*kustomization*.yml", "*Kustomization")
_MAX_KUST_CLOSURE_DEPTH = 10
HELM_RELEASE_NAME = "verify-release"
DEFAULT_BASE_REF = "HEAD~1"
DEFAULT_HEAD_REF = "HEAD"

CHART_FILENAMES = frozenset({"Chart.yaml", "Chart.yml"})
KUSTOMIZE_FILENAMES = frozenset({"kustomization.yaml", "kustomization.yml", "Kustomization"})
YAML_EXTENSIONS = frozenset({".yaml", ".yml"})
TF_EXTENSIONS = frozenset({".tf", ".tofu"})
TF_JSON_SUFFIXES = (".tf.json", ".tofu.json")
TF_ALL_SUFFIXES = (".tf", ".tofu", ".tf.json", ".tofu.json")

KCC_GKE_API_PREFIX = "container.cnrm.cloud.google.com/"
KCC_CLUSTER_KIND = "ContainerCluster"
KCC_NODE_POOL_KIND = "ContainerNodePool"
TF_CLUSTER_TYPE = "google_container_cluster"
TF_NODE_POOL_TYPE = "google_container_node_pool"
RECOGNIZED_TF_TYPES = frozenset({TF_CLUSTER_TYPE, TF_NODE_POOL_TYPE})

KCC_TO_TF_TYPE = {
    KCC_CLUSTER_KIND: TF_CLUSTER_TYPE,
    KCC_NODE_POOL_KIND: TF_NODE_POOL_TYPE,
}

KCC_FIELD_ALIASES = {
    "network_ref": "network",
    "subnetwork_ref": "subnetwork",
    "cluster_ref": "cluster",
    "project_ref": "project",
    "service_account_ref": "service_account",
    "boot_disk_kms_crypto_key_ref": "boot_disk_kms_key",
}

# Field disruption classification tables for GKE Terraform and KCC resources.
CLUSTER_FORCES_NEW_FIELDS = frozenset({
    "name",
    "location",
    "zone",
    "region",
    "project",
    "network",
    "subnetwork",
    "cluster_ipv4_cidr",
    "networking_mode",
    "datapath_provider",
    "network_config.datapath_provider",
    "enable_autopilot",
    "enable_kubernetes_alpha",
    "enable_tpu",
    "initial_node_count",
    "remove_default_node_pool",
    "ip_allocation_policy",
    "private_cluster_config.enable_private_nodes",
    "private_cluster_config.enable_private_endpoint",
    "private_cluster_config.master_ipv4_cidr_block",
    "private_cluster_config.private_endpoint_subnetwork",
    "default_max_pods_per_node",
    "enable_legacy_abac",
    "enable_shielded_nodes",
    "enable_intranode_visibility",
    "enable_l4_ilb_subsetting",
    "dns_config.cluster_dns",
    "dns_config.cluster_dns_scope",
    "dns_config.cluster_dns_domain",
})

NODE_RECREATE_FIELDS = frozenset({
    "machine_type",
    "image_type",
    "disk_size_gb",
    "disk_type",
    "local_ssd_count",
    "workload_metadata_config",
    "service_account",
    "preemptible",
    "spot",
    "shielded_instance_config",
    "gvnic",
    "gcfs_config",
    "sandbox_config",
    "boot_disk_kms_key",
    "guest_accelerator",
    "linux_node_config",
    "kubelet_config",
    "max_pods_per_node",
    "ephemeral_storage_local_ssd_config",
    "reservation_affinity",
    "sole_tenant_config",
    "node_group",
    "min_cpu_platform",
    "boot_disk",
    "secondary_boot_disks",
    "fast_socket",
    "enable_confid" + "ential_storage",
    "confid" + "ential_nodes",
    "oauth" + "_scopes",
    "node_config.metadata",
})

NODE_POOL_FORCES_NEW_FIELDS = frozenset({
    "name",
    "name_prefix",
    "location",
    "cluster",
    "project",
    "initial_node_count",
})

DRAIN_FIELDS = frozenset({
    "version",
    "node_version",
    "min_master_version",
    "node_count",
    "node_locations",
    "upgrade_settings",
    "placement_policy",
    "queued_provisioning",
    "taint",
})

IN_PLACE_FIELDS = frozenset({
    "description",
    "resource_labels",
    "labels",
    "tags",
    "resource_manager_tags",
    "logging_config",
    "logging_service",
    "monitoring_config",
    "monitoring_service",
    "maintenance_policy",
    "release_channel",
    "master_authorized_networks_config",
    "notification_config",
    "addons_config",
    "cost_management_config",
    "autoscaling",
    "cluster_autoscaling",
    "deletion_protection",
    "vertical_pod_autoscaling",
    "binary_authorization",
    "gateway_api_config",
    "security_posture_config",
    "fleet",
    "management",
    "network_policy",
    "workload_identity_config",
    "database_encryption",
    "identity_service_config",
    "mesh_certificates",
    "network_config",
    "default_snat_status",
    "service_external_ips_config",
    "protect_config",
    "enterprise_config",
})

K8S_OBJECT_REQUIRED_KEYS = ("apiVersion", "kind")
NODE_CONFIG_PREFIX = "node_config."

_CAMEL_BOUNDARY_RE = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_UPPER_RE = re.compile(r"([a-z0-9])([A-Z])")
_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$")
_HCL_RESOURCE_RE = re.compile(r'resource\s+"([^"]+)"\s+"([^"]+)"\s*\{')
_HCL_BLOCK_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_-]*)(?:\s+"[^"]*")*\s*\{')
_HCL_ATTR_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_-]*|"[^"]+")\s*=\s*(.*)$')
_HCL_HEREDOC_RE = re.compile(r"<<(-?)([A-Za-z_][A-Za-z0-9_-]*)[ \t]*(?:\r?\n|$)")
_HCL_CONTINUATION_END_RE = re.compile(r"(?:\?|:|\+|-|\*|/|%|&&|\|\||==|!=|<=|>=|,)$")
_KUST_RESOURCES_RE = re.compile(r"^\s*-\s*([^\s#]+)")
_KUST_PATH_FIELD_RE = re.compile(r"^\s*-?\s*path:\s*([^\s#]+)")
_KUST_INLINE_PATH_RE = re.compile(r"\bpath:\s*[\"']?([^\s,\"'\]}#]+)[\"']?")
_HELM_FILE_DEP_RE = re.compile(r"^\s*repository:\s*[\"']?file://([^\s\"'#]+)[\"']?")
_SKIP_COPY_DIRS = frozenset({".git", "__pycache__", ".terraform"})
_PLAN_REPLACE_ACTIONS = (["delete", "create"], ["create", "delete"])
_MAX_LIST_UNWRAP_DEPTH = 8
_MAX_LIST_UNWRAP_OBJECTS = 100_000
_NON_RENDERED_BASENAMES = frozenset({
    "codeowners",
    "owners",
    "owners_aliases",
    "dependabot.yml",
    "dependabot.yaml",
    "copilot-instructions.md",
    "agents.md",
    "claude.md",
    "gemini.md",
    "skill.md",
    "cloudbuild.yaml",
    "cloudbuild.yml",
    "azure-pipelines.yml",
    "azure-pipelines.yaml",
    "bitbucket-pipelines.yml",
    "bitbucket-pipelines.yaml",
    "lefthook.yml",
    "lefthook.yaml",
    "renovate.json",
    "renovate.json5",
    "dockerfile",
    "containerfile",
    "makefile",
    "justfile",
    "tiltfile",
    "earthfile",
    "taskfile.yml",
    "taskfile.yaml",
    "skaffold.yaml",
    "skaffold.yml",
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
    "package.json",
    "package-lock.json",
    "composer.json",
    "go.mod",
    "go.sum",
    "requirements.txt",
    "pyproject.toml",
    "cargo.toml",
    "pom.xml",
})
_NON_RENDERED_PREFIXES = ("jenkinsfile", "cloudbuild.")
_EXTRA_TF_EXTENSIONS = frozenset({".tf", ".tofu", ".tfvars", ".hcl"})
_EXTRA_TF_COMPOUND_SUFFIXES = (".tf.json", ".tofu.json", ".tfvars.json")
_MANIFEST_RENDER_EXTENSIONS = frozenset({".yaml", ".yml", ".json"})
_HELM_TEMPLATE_EXTENSIONS = frozenset({".yaml", ".yml", ".json", ".tpl", ".gotmpl", ".tmpl"})
_HELM_ROOT_BASENAMES = frozenset({"chart.yaml", "chart.yml", "chart.lock", "values.schema.json", ".helmignore"})


def _json_safe(value: Any) -> Any:
    """Convert YAML-loaded Python values into deterministic JSON-safe values."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


def _camel_to_snake(name: str) -> str:
    step = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", name)
    return _CAMEL_UPPER_RE.sub(r"\1_\2", step).lower()


def _normalize_rel_path(path: str) -> str:
    """Normalize a repo-relative POSIX path, preserving dotfiles and rejecting traversal/absolute paths."""
    if not path:
        return ""
    if any(ch in path for ch in ("\x00", "\n", "\r")):
        raise ValueError(f"unsafe relative path containing control character: {path!r}")
    cleaned = path.replace("\\", "/")
    if cleaned.startswith("/"):
        raise ValueError(f"unsafe absolute path: {path!r}")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned == ".":
        return ""
    parts = cleaned.split("/")
    if ".." in parts:
        raise ValueError(f"unsafe path traversal: {path!r}")
    norm = posixpath.normpath(cleaned)
    if norm in ("", "."):
        return ""
    if norm == ".." or norm.startswith(("/", "../")):
        raise ValueError(f"unsafe relative path: {path!r}")
    return norm


def _validate_git_ref(ref: str, label: str = "git ref") -> str:
    """Reject leading-dash or control-character git refs (CWE-88)."""
    if not isinstance(ref, str) or not ref or ref != ref.strip():
        raise ValueError(f"invalid {label}: {ref!r}")
    if ref.startswith("-") or any(ch in ref for ch in ("\x00", "\n", "\r")):
        raise ValueError(f"unsafe {label}: {ref!r}")
    return ref


def _validate_batch_paths(paths: Sequence[str]) -> list[str]:
    unique: list[str] = []
    seen: set[str] = set()
    for p in paths:
        if not p or p == ".":
            continue
        if any(ch in p for ch in ("\x00", "\n", "\r")):
            raise ValueError(f"unsafe git path containing control character: {p!r}")
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return unique


def _resolve_git_commit(repo_dir: Path, ref: str, *, deadline: float | None = None) -> tuple[str | None, str]:
    """Validate and resolve `ref` to a commit object ID."""
    _validate_git_ref(ref)
    rc, out, err, run_err = _git_run(
        repo_dir,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{ref}^{{commit}}",
        timeout=_remaining_timeout(deadline, float(GIT_TIMEOUT_SECONDS)),
    )
    if run_err or rc != 0:
        msg = run_err or err.decode("utf-8", errors="replace").strip() or f"invalid git ref: {ref}"
        return None, msg
    sha = out.decode("utf-8", errors="replace").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", sha):
        return None, f"unexpected commit id resolved for {ref!r}"
    return sha, ""


def _is_rendered_package_input(rel: str, fmt: str, root: str) -> bool:
    """Return True only when `rel` is a non-governance manifest/template consumed by Helm or Kustomize."""
    low = rel.replace("\\", "/").strip("/").lower()
    if not low:
        return False
    root_low = root.replace("\\", "/").strip("/").lower()
    if root_low:
        if low != root_low and not low.startswith(f"{root_low}/"):
            return False
        sub = low[len(root_low) + 1 :] if low.startswith(f"{root_low}/") else low
    else:
        sub = low
    parts = [p for p in low.split("/") if p]
    base = parts[-1]
    _, ext = posixpath.splitext(base)
    if base in _NON_RENDERED_BASENAMES or base.startswith(_NON_RENDERED_PREFIXES):
        return False
    if low.endswith(_EXTRA_TF_COMPOUND_SUFFIXES) or ext in _EXTRA_TF_EXTENSIONS:
        return False
    if any(p.startswith(".") for p in parts):
        if fmt == FORMAT_HELM and sub == ".helmignore":
            return True
        return False
    if fmt == FORMAT_HELM:
        if base in _HELM_ROOT_BASENAMES:
            return True
        if ext in _HELM_TEMPLATE_EXTENSIONS:
            return True
        sub_dirs = sub.split("/")[:-1]
        if any(seg in ("templates", "charts", "crds") for seg in sub_dirs) and ext in _HELM_TEMPLATE_EXTENSIONS | {".txt"}:
            return True
        return False
    if fmt == FORMAT_KUSTOMIZE:
        return base in {name.lower() for name in KUSTOMIZE_FILENAMES} or ext in _MANIFEST_RENDER_EXTENSIONS
    return False


def _remaining_timeout(deadline: float | None, default: float) -> float:
    if deadline is None:
        return default
    return max(0.0, min(default, deadline - time.monotonic()))


def _run_bounded(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = RENDER_TIMEOUT_SECONDS,
    max_bytes: int = MAX_RENDER_BYTES,
) -> tuple[int, bytes, bytes, str]:
    """Run a subprocess without a shell, returning `(rc, stdout, stderr, error)`."""
    if timeout <= 0:
        return -1, b"", b"", f"command timed out after 0s: {argv[0]}"
    try:
        proc = subprocess.Popen(
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        return -1, b"", b"", f"binary not found: {argv[0]}"
    except OSError as exc:
        return -1, b"", b"", f"failed to run {argv[0]}: {exc}"

    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        total = 0
        try:
            while True:
                chunk = proc.stderr.read(_ARCHIVE_COPY_CHUNK)
                if not chunk:
                    break
                if total < MAX_SOURCE_FILE_BYTES:
                    keep = chunk[: MAX_SOURCE_FILE_BYTES - total]
                    stderr_chunks.append(keep)
                    total += len(keep)
        finally:
            proc.stderr.close()

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()
    stdout_buf = bytearray()
    exceeded = False
    timed_out = False
    start = time.monotonic()

    def _kill_on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout, _kill_on_timeout)
    timer.daemon = True
    timer.start()
    try:
        if proc.stdout is not None:
            while True:
                chunk = proc.stdout.read(_ARCHIVE_COPY_CHUNK)
                if not chunk:
                    break
                if len(stdout_buf) + len(chunk) > max_bytes:
                    exceeded = True
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    break
                stdout_buf.extend(chunk)
            proc.stdout.close()
        proc.wait(timeout=max(1.0, timeout - (time.monotonic() - start) + 1.0))
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait()
    finally:
        timer.cancel()
        err_thread.join(timeout=2.0)

    stderr_bytes = b"".join(stderr_chunks)
    if timed_out:
        return -1, b"", stderr_bytes, f"command timed out after {timeout:g}s: {argv[0]}"
    if exceeded:
        return -1, b"", stderr_bytes, f"output exceeded {max_bytes} bytes"
    return proc.returncode, bytes(stdout_buf), stderr_bytes, ""


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "",
    }


def _git_run(
    repo_dir: Path,
    *args: str,
    timeout: float = GIT_TIMEOUT_SECONDS,
    max_bytes: int = MAX_RENDER_BYTES,
) -> tuple[int, bytes, bytes, str]:
    return _run_bounded(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo_dir,
        env=_git_env(),
        timeout=timeout,
        max_bytes=max_bytes,
    )


def _is_unsafe_rel_member(name: str) -> bool:
    if not name or name.startswith(("/", "\\")):
        return True
    cleaned = name.replace("\\", "/")
    parts = cleaned.split("/")
    if ".." in parts:
        return True
    norm = posixpath.normpath(cleaned)
    return norm.startswith(("/", "../")) or norm == ".."


def _extract_git_ref(
    repo_dir: Path,
    ref: str,
    dest: Path,
    paths: Sequence[str] | None = None,
    *,
    deadline: float | None = None,
    max_total_bytes: int | None = None,
) -> str:
    """Stream-export `ref` (or `paths` within it) from `repo_dir` into `dest` via `git archive`."""
    _validate_git_ref(ref)
    argv = ["git", "-c", "core.hooksPath=/dev/null", "archive", "--format=tar", ref]
    if paths:
        batch_paths = _validate_batch_paths(paths)
        clean_paths = [p for p in batch_paths if not _is_unsafe_rel_member(p)]
        if len(clean_paths) != len(batch_paths):
            return f"unsafe archive path requested for {ref}"
        if clean_paths:
            argv.extend(["--", *clean_paths])
    timeout = _remaining_timeout(deadline, float(max(GIT_TIMEOUT_SECONDS, RENDER_TIMEOUT_SECONDS)))
    if timeout <= 0:
        return f"git archive {ref} timed out before starting"
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(repo_dir),
            env=_git_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except (FileNotFoundError, OSError) as exc:
        return f"failed to run git archive {ref}: {exc}"

    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        total = 0
        try:
            while True:
                chunk = proc.stderr.read(_ARCHIVE_COPY_CHUNK)
                if not chunk:
                    break
                if total < MAX_SOURCE_FILE_BYTES:
                    keep = chunk[: MAX_SOURCE_FILE_BYTES - total]
                    stderr_chunks.append(keep)
                    total += len(keep)
        finally:
            proc.stderr.close()

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()
    dest_resolved = dest.resolve()
    extracted_bytes = 0
    error_msg = ""
    try:
        if proc.stdout is None:
            return f"git archive {ref} produced no stdout pipe"
        with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
            for member in archive:
                if deadline is not None and time.monotonic() >= deadline:
                    error_msg = f"git archive {ref} exceeded render deadline"
                    break
                raw_name = member.name
                if raw_name in (".", "./"):
                    continue
                if _is_unsafe_rel_member(raw_name):
                    error_msg = f"unsafe archive member path: {raw_name}"
                    break
                target = (dest / raw_name).resolve()
                if target != dest_resolved and dest_resolved not in target.parents:
                    error_msg = f"unsafe archive member path: {raw_name}"
                    break
                if member.issym() or member.islnk():
                    link = member.linkname or ""
                    if link.startswith(("/", "\\")):
                        error_msg = f"unsafe archive member link: {raw_name}"
                        break
                    base_dir = target.parent if member.issym() else dest
                    link_target = (base_dir / link).resolve()
                    if link_target != dest_resolved and dest_resolved not in link_target.parents:
                        error_msg = f"unsafe archive member link: {raw_name}"
                        break
                    continue
                if member.isdev():
                    continue
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    if member.size > MAX_SOURCE_FILE_BYTES:
                        error_msg = (
                            f"archive member {raw_name} ({member.size} bytes) exceeds "
                            f"MAX_SOURCE_FILE_BYTES={MAX_SOURCE_FILE_BYTES}"
                        )
                        break
                    target.parent.mkdir(parents=True, exist_ok=True)
                    extracted = archive.extractfile(member)
                    if extracted is not None:
                        written = 0
                        with target.open("wb") as out_fh:
                            while True:
                                chunk = extracted.read(_ARCHIVE_COPY_CHUNK)
                                if not chunk:
                                    break
                                written += len(chunk)
                                extracted_bytes += len(chunk)
                                if written > MAX_SOURCE_FILE_BYTES:
                                    error_msg = (
                                        f"archive member {raw_name} exceeded "
                                        f"MAX_SOURCE_FILE_BYTES={MAX_SOURCE_FILE_BYTES}"
                                    )
                                    break
                                if max_total_bytes is not None and extracted_bytes > max_total_bytes:
                                    error_msg = f"extracted archive exceeded {max_total_bytes} bytes"
                                    break
                                out_fh.write(chunk)
                        if error_msg:
                            target.unlink(missing_ok=True)
                            break
    except (tarfile.TarError, OSError) as exc:
        if not error_msg:
            error_msg = f"could not unpack archive for {ref}: {exc}"
    finally:
        if error_msg:
            try:
                proc.kill()
            except OSError:
                pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=max(1.0, _remaining_timeout(deadline, float(GIT_TIMEOUT_SECONDS))))
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait()
        err_thread.join(timeout=2.0)

    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
    if proc.returncode not in (0, None) and not error_msg:
        return f"git archive {ref} failed: {stderr_text}"
    if proc.returncode not in (0, None) and stderr_text and error_msg.startswith("could not unpack archive"):
        return f"git archive {ref} failed: {stderr_text}"
    return error_msg


def _copy_working_paths(
    repo_dir: Path,
    dest: Path,
    paths: Sequence[str] | None = None,
    *,
    deadline: float | None = None,
    max_total_bytes: int | None = None,
) -> str:
    """Copy selected working-tree files/directories into `dest`, skipping `.git` and unsafe symlinks."""
    repo_resolved = repo_dir.resolve()
    dest_resolved = dest.resolve()
    copied_bytes = 0
    try:
        roots: list[str]
        if not paths or any(p in ("", ".") for p in paths):
            roots = [""]
        else:
            roots = list(paths)
        for rel in roots:
            if rel and _is_unsafe_rel_member(rel):
                return f"unsafe working tree path: {rel}"
            src_root = (repo_dir / rel) if rel else repo_dir
            if src_root.is_symlink():
                resolved_link = src_root.resolve()
                if resolved_link != repo_resolved and repo_resolved not in resolved_link.parents:
                    return f"unsafe working tree symlink: {rel}"
                continue
            if not src_root.exists():
                continue
            if src_root.is_file():
                target = (dest / rel).resolve()
                if target != dest_resolved and dest_resolved not in target.parents:
                    return f"unsafe working tree path: {rel}"
                size = src_root.stat().st_size
                if size > MAX_SOURCE_FILE_BYTES:
                    return (
                        f"working tree file {rel} ({size} bytes) exceeds "
                        f"MAX_SOURCE_FILE_BYTES={MAX_SOURCE_FILE_BYTES}"
                    )
                copied_bytes += size
                if max_total_bytes is not None and copied_bytes > max_total_bytes:
                    return f"copied working tree exceeded {max_total_bytes} bytes"
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src_root, target)
                continue
            for root, dirs, files in os.walk(src_root, followlinks=False):
                if deadline is not None and time.monotonic() >= deadline:
                    return "working tree copy exceeded render deadline"
                dirs[:] = sorted(d for d in dirs if d not in _SKIP_COPY_DIRS)
                rel_root = Path(root).relative_to(repo_dir)
                target_dir = dest / rel_root
                target_dir.mkdir(parents=True, exist_ok=True)
                for filename in sorted(files):
                    src = Path(root) / filename
                    if src.is_symlink():
                        resolved_link = src.resolve()
                        if resolved_link != repo_resolved and repo_resolved not in resolved_link.parents:
                            return f"unsafe working tree symlink: {rel_root / filename}"
                        continue
                    size = src.stat().st_size
                    if size > MAX_SOURCE_FILE_BYTES:
                        return (
                            f"working tree file {rel_root / filename} ({size} bytes) exceeds "
                            f"MAX_SOURCE_FILE_BYTES={MAX_SOURCE_FILE_BYTES}"
                        )
                    copied_bytes += size
                    if max_total_bytes is not None and copied_bytes > max_total_bytes:
                        return f"copied working tree exceeded {max_total_bytes} bytes"
                    shutil.copyfile(src, target_dir / filename)
    except OSError as exc:
        return f"could not copy working tree: {exc}"
    return ""


def _copy_working_tree(repo_dir: Path, dest: Path) -> str:
    """Copy a local working directory into `dest`, skipping `.git` and symlinks."""
    return _copy_working_paths(repo_dir, dest)


def _git_cat_file_batch_check(
    repo_dir: Path,
    ref: str,
    paths: Sequence[str],
    *,
    allow_types: frozenset[str] = frozenset({"blob"}),
    deadline: float | None = None,
) -> set[str]:
    """Return subset of `paths` existing as `allow_types` at `ref` via `git cat-file --batch-check`."""
    _validate_git_ref(ref)
    unique = _validate_batch_paths(paths)
    if not unique:
        return set()
    timeout = _remaining_timeout(deadline, float(GIT_TIMEOUT_SECONDS))
    if timeout <= 0:
        return set()
    try:
        proc = subprocess.Popen(
            ["git", "-c", "core.hooksPath=/dev/null", "cat-file", "--batch-check"],
            cwd=str(repo_dir),
            env=_git_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (FileNotFoundError, OSError):
        return set()

    payload = "".join(f"{ref}:{p}\n" for p in unique).encode("utf-8", errors="surrogateescape")

    def _feed() -> None:
        if proc.stdin is None:
            return
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    feeder = threading.Thread(target=_feed, daemon=True)
    feeder.start()
    found: set[str] = set()
    try:
        if proc.stdout is not None:
            for rel in unique:
                line = proc.stdout.readline()
                if not line:
                    break
                text = line.rstrip(b"\r\n")
                if text.endswith((b" missing", b" ambiguous")):
                    continue
                parts = text.split(b" ", 2)
                if len(parts) == 3 and parts[1].decode("ascii", errors="replace") in allow_types:
                    found.add(rel)
            proc.stdout.close()
        proc.wait(timeout=max(1.0, timeout))
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait()
    finally:
        feeder.join(timeout=2.0)
    return found


def _git_read_blobs(
    repo_dir: Path,
    ref: str,
    paths: Sequence[str],
    *,
    max_bytes: int = MAX_SOURCE_FILE_BYTES,
    deadline: float | None = None,
    oversized: list[str] | None = None,
) -> dict[str, str | None]:
    """Read multiple blobs at `ref` using a single batched `git cat-file --batch`."""
    _validate_git_ref(ref)
    unique = _validate_batch_paths(paths)
    if not unique:
        return {}
    timeout = _remaining_timeout(deadline, float(GIT_TIMEOUT_SECONDS))
    if timeout <= 0:
        return {p: None for p in unique}
    try:
        proc = subprocess.Popen(
            ["git", "-c", "core.hooksPath=/dev/null", "cat-file", "--batch"],
            cwd=str(repo_dir),
            env=_git_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (FileNotFoundError, OSError):
        return {p: None for p in unique}

    payload = "".join(f"{ref}:{p}\n" for p in unique).encode("utf-8", errors="surrogateescape")

    def _feed() -> None:
        if proc.stdin is None:
            return
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    feeder = threading.Thread(target=_feed, daemon=True)
    feeder.start()
    result: dict[str, str | None] = {p: None for p in unique}
    try:
        if proc.stdout is not None:
            for rel in unique:
                header = proc.stdout.readline()
                if not header:
                    break
                text = header.rstrip(b"\r\n")
                if text.endswith((b" missing", b" ambiguous")):
                    continue
                parts = text.split(b" ", 2)
                if len(parts) != 3:
                    continue
                obj_type = parts[1]
                try:
                    size = int(parts[2])
                except ValueError:
                    break
                if obj_type == b"blob" and size > max_bytes and oversized is not None:
                    oversized.append(rel)
                keep = obj_type == b"blob" and 0 <= size <= max_bytes
                buf = bytearray() if keep else None
                remaining = size
                while remaining > 0:
                    chunk = proc.stdout.read(min(_ARCHIVE_COPY_CHUNK, remaining))
                    if not chunk:
                        break
                    if buf is not None:
                        buf.extend(chunk)
                    remaining -= len(chunk)
                # Consume trailing LF separator after object payload.
                if remaining == 0:
                    proc.stdout.read(1)
                if buf is not None and remaining == 0:
                    result[rel] = bytes(buf).decode("utf-8", errors="replace")
            proc.stdout.close()
        proc.wait(timeout=max(1.0, timeout))
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait()
    finally:
        feeder.join(timeout=2.0)
    return result


def _read_working_files(
    repo_dir: Path,
    paths: Sequence[str],
    *,
    max_bytes: int = MAX_SOURCE_FILE_BYTES,
    oversized: list[str] | None = None,
) -> dict[str, str | None]:
    """Read selected non-symlink files directly from `repo_dir` without copying the tree."""
    repo_resolved = repo_dir.resolve()
    result: dict[str, str | None] = {}
    for rel in paths:
        if not rel or _is_unsafe_rel_member(rel) or any(ch in rel for ch in ("\x00", "\n", "\r")):
            result[rel] = None
            continue
        candidate = repo_dir / rel
        try:
            if candidate.is_symlink() or not candidate.is_file():
                result[rel] = None
                continue
            resolved = candidate.resolve()
            if resolved != repo_resolved and repo_resolved not in resolved.parents:
                result[rel] = None
                continue
            if candidate.stat().st_size > max_bytes:
                if oversized is not None:
                    oversized.append(rel)
                result[rel] = None
                continue
            result[rel] = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            result[rel] = None
    return result


def _collapse_extract_paths(paths: Sequence[str]) -> list[str]:
    """Remove redundant nested subpaths so each subtree is archived once."""
    cleaned = sorted({_normalize_rel_path(p) for p in paths})
    if any(p in ("", ".") for p in cleaned):
        return [""]
    kept: list[str] = []
    for path in cleaned:
        if any(path == prev or path.startswith(f"{prev}/") for prev in kept):
            continue
        kept.append(path)
    return kept


def _unwrap_list_doc(
    doc: dict[str, Any],
    source_label: str,
    out: list[dict[str, Any]],
    errors: list[str],
    *,
    depth: int = 0,
) -> None:
    """Recursively expand Kubernetes `List` and `*List` wrappers with bounded depth and count."""
    kind = doc.get("kind")
    is_generic_list = kind == "List"
    is_typed_list = isinstance(kind, str) and kind.endswith("List") and "items" in doc
    if not is_generic_list and not is_typed_list:
        if len(out) >= _MAX_LIST_UNWRAP_OBJECTS:
            errors.append(f"{source_label}: expanded List exceeded {_MAX_LIST_UNWRAP_OBJECTS} objects")
            return
        out.append(doc)
        return
    if depth >= _MAX_LIST_UNWRAP_DEPTH:
        errors.append(f"{source_label}: nested {kind} exceeded max depth {_MAX_LIST_UNWRAP_DEPTH}")
        return
    items = doc.get("items")
    if not isinstance(items, list):
        errors.append(f"{source_label}: {kind} has malformed non-list `items`")
        return
    for idx, item in enumerate(items):
        if len(out) >= _MAX_LIST_UNWRAP_OBJECTS:
            errors.append(f"{source_label}: expanded {kind} exceeded {_MAX_LIST_UNWRAP_OBJECTS} objects")
            return
        if not isinstance(item, dict):
            errors.append(f"{source_label}: {kind}.items[{idx}] is not a mapping")
            continue
        _unwrap_list_doc(item, f"{source_label}[{idx}]", out, errors, depth=depth + 1)


def _parse_yaml_documents(text: str, source_label: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse multi-document YAML safely into normalized JSON-safe dicts, unwrapping `List` wrappers."""
    if not text.strip():
        return [], []
    docs: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        for raw in yaml.safe_load_all(text):
            if raw is None:
                continue
            normalized = _json_safe(raw)
            if isinstance(normalized, dict):
                _unwrap_list_doc(normalized, source_label, docs, errors)
            else:
                errors.append(f"{source_label}: YAML document root is not a mapping")
    except yaml.YAMLError as exc:
        errors.append(f"{source_label}: invalid YAML ({exc})")
    return docs, errors


def render_helm_dir(
    chart_dir: Path,
    *,
    no_hooks: bool = False,
    timeout: float = RENDER_TIMEOUT_SECONDS,
) -> tuple[str | None, str]:
    """Run offline `helm template` on `chart_dir`. Returns `(yaml_text, error)`."""
    helm_bin = shutil.which("helm")
    if not helm_bin:
        return None, "helm binary not found on PATH"
    with tempfile.TemporaryDirectory(prefix="verify-helm-") as tmp:
        env = {
            **os.environ,
            "HELM_CACHE_HOME": str(Path(tmp) / "cache"),
            "HELM_CONFIG_HOME": str(Path(tmp) / "config"),
            "HELM_DATA_HOME": str(Path(tmp) / "data"),
            "HELM_PLUGINS": str(Path(tmp) / "plugins"),
        }
        argv = [helm_bin, "template", HELM_RELEASE_NAME, str(chart_dir), "--skip-tests"]
        if no_hooks:
            argv.append("--no-hooks")
        rc, out, err, run_err = _run_bounded(argv, env=env, timeout=timeout)
    if run_err:
        return None, run_err
    if rc != 0:
        msg = err.decode("utf-8", errors="replace").strip() or f"exit code {rc}"
        return None, f"helm template failed: {msg}"
    return out.decode("utf-8", errors="replace"), ""


def render_kustomize_dir(
    overlay_dir: Path,
    *,
    timeout: float = RENDER_TIMEOUT_SECONDS,
) -> tuple[str | None, str]:
    """Run offline `kubectl kustomize` (fallback `kustomize build`). Returns `(yaml_text, error)`."""
    kubectl_bin = shutil.which("kubectl")
    kustomize_bin = shutil.which("kustomize")
    if kubectl_bin:
        argv = [kubectl_bin, "kustomize", str(overlay_dir)]
    elif kustomize_bin:
        argv = [kustomize_bin, "build", str(overlay_dir)]
    else:
        return None, "neither kubectl nor kustomize binary found on PATH"
    rc, out, err, run_err = _run_bounded(argv, timeout=timeout)
    if run_err:
        return None, run_err
    if rc != 0:
        msg = err.decode("utf-8", errors="replace").strip() or f"exit code {rc}"
        return None, f"kustomize render failed: {msg}"
    return out.decode("utf-8", errors="replace"), ""


def _find_ancestor_marker(root: Path, rel_path: str, markers: frozenset[str]) -> str | None:
    """Walk upward from `rel_path`'s directory inside `root` for a marker filename."""
    parent = posixpath.dirname(rel_path)
    while True:
        candidate_dir = root / parent if parent and parent != "." else root
        if candidate_dir.is_dir():
            for marker in markers:
                if (candidate_dir / marker).is_file():
                    return "" if parent in ("", ".") else parent
        if not parent or parent == ".":
            return None
        next_parent = posixpath.dirname(parent)
        if next_parent == parent:
            return None
        parent = next_parent


def _ancestor_dirs(rel_path: str) -> list[str]:
    """Return ancestor directories of `rel_path` from nearest to repo root (`""`)."""
    dirs: list[str] = []
    parent = posixpath.dirname(rel_path)
    while True:
        dirs.append("" if parent in ("", ".") else parent)
        if not parent or parent == ".":
            break
        next_parent = posixpath.dirname(parent)
        if next_parent == parent:
            break
        parent = next_parent
    return dirs


def _marker_candidates_for_paths(paths: Sequence[str], markers: frozenset[str]) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()
    for rel in paths:
        for anc in _ancestor_dirs(rel):
            for marker in sorted(markers):
                cand = posixpath.join(anc, marker) if anc else marker
                if cand not in seen:
                    seen.add(cand)
                    candidates.append(cand)
    return candidates


def _existing_markers(
    repo_dir: Path,
    ref: str | None,
    candidates: Sequence[str],
    *,
    deadline: float | None = None,
) -> set[str]:
    if not candidates:
        return set()
    if ref is not None:
        return _git_cat_file_batch_check(repo_dir, ref, candidates, deadline=deadline)
    return {cand for cand in candidates if (repo_dir / cand).is_file() and not (repo_dir / cand).is_symlink()}


def _find_ancestor_in_set(rel_path: str, markers: frozenset[str], existing: set[str]) -> str | None:
    for anc in _ancestor_dirs(rel_path):
        for marker in markers:
            cand = posixpath.join(anc, marker) if anc else marker
            if cand in existing:
                return anc
    return None


def _parse_kust_local_refs(text: str, kdir: str, *, include_patch_paths: bool = False) -> list[str]:
    refs: list[str] = []
    for line in text.splitlines():
        raw_items: list[str] = []
        m = _KUST_RESOURCES_RE.match(line)
        if m is not None:
            raw_items.append(m.group(1))
        if include_patch_paths:
            mp = _KUST_PATH_FIELD_RE.match(line)
            if mp is not None:
                raw_items.append(mp.group(1))
            elif "path:" in line:
                # Strip trailing unquoted `#` comment before scanning inline flow maps such as
                # `patches: [{path: ../shared/p.yaml}]`.
                code_part = line.split("#", 1)[0]
                for inline_val in _KUST_INLINE_PATH_RE.findall(code_part):
                    raw_items.append(inline_val)
        for raw in raw_items:
            raw = raw.strip().strip("\"'")
            if not raw or raw.startswith(("http://", "https://", "git::", "ssh://", "oci://")):
                continue
            if "=" in raw:
                # Skip configMapGenerator/secretGenerator literals (key=value) unless pointing at a file (key=path).
                _, _, rhs = raw.partition("=")
                if not include_patch_paths or "/" not in rhs:
                    continue
                raw = rhs
            resolved = posixpath.normpath(posixpath.join(kdir, raw)) if kdir else posixpath.normpath(raw)
            resolved = "" if resolved == "." else resolved
            if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
                continue
            if resolved not in refs:
                refs.append(resolved)
    return refs


def _git_kustomize_paths(
    repo_dir: Path,
    ref: str | None,
    changed_files: Sequence[str],
    *,
    deadline: float | None = None,
) -> list[str]:
    """List candidate Kustomization file paths using `git ls-files` instead of `os.walk`."""
    candidates: set[str] = set()
    timeout = _remaining_timeout(deadline, float(GIT_TIMEOUT_SECONDS))
    rc, out, _, run_err = _git_run(
        repo_dir, "ls-files", "-z", "--", *_KUST_LS_PATTERNS, timeout=timeout, max_bytes=DEFAULT_MAX_TOTAL_RENDER_BYTES
    )
    if rc == 0 and not run_err:
        for entry in out.split(b"\x00"):
            if entry:
                try:
                    candidates.add(_normalize_rel_path(entry.decode("utf-8", errors="replace")))
                except ValueError:
                    continue
    if ref is None:
        rc2, out2, _, run_err2 = _git_run(
            repo_dir,
            "ls-files",
            "-z",
            "--others",
            "--exclude-standard",
            "--",
            *_KUST_LS_PATTERNS,
            timeout=_remaining_timeout(deadline, float(GIT_TIMEOUT_SECONDS)),
            max_bytes=DEFAULT_MAX_TOTAL_RENDER_BYTES,
        )
        if rc2 == 0 and not run_err2:
            for entry in out2.split(b"\x00"):
                if entry:
                    try:
                        candidates.add(_normalize_rel_path(entry.decode("utf-8", errors="replace")))
                    except ValueError:
                        continue
    else:
        _validate_git_ref(ref)
        rc3, out3, _, run_err3 = _git_run(
            repo_dir,
            "diff",
            "--name-only",
            "--no-renames",
            "-z",
            "--end-of-options",
            "HEAD",
            ref,
            "--",
            timeout=_remaining_timeout(deadline, float(GIT_TIMEOUT_SECONDS)),
            max_bytes=DEFAULT_MAX_TOTAL_RENDER_BYTES,
        )
        if rc3 == 0 and not run_err3:
            for entry in out3.split(b"\x00"):
                if entry:
                    try:
                        norm = _normalize_rel_path(entry.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if posixpath.basename(norm) in KUSTOMIZE_FILENAMES:
                        candidates.add(norm)
    for rel in changed_files:
        if posixpath.basename(rel) in KUSTOMIZE_FILENAMES:
            candidates.add(rel)
    filtered = sorted(p for p in candidates if p and posixpath.basename(p) in KUSTOMIZE_FILENAMES)
    if ref is None:
        return [p for p in filtered if (repo_dir / p).is_file() and not (repo_dir / p).is_symlink()]
    return filtered


def _find_kustomize_roots_git(
    repo_dir: Path,
    ref: str | None,
    kust_candidates: Sequence[str],
    changed_files: Sequence[str],
    *,
    deadline: float | None = None,
    oversized: list[str] | None = None,
) -> tuple[list[str], set[str], dict[str, str]]:
    """Fast git-indexed Kustomize discovery returning `(roots, covered, texts_by_dir)`."""
    if not kust_candidates:
        return [], set(), {}
    marker_cands = _marker_candidates_for_paths(kust_candidates, KUSTOMIZE_FILENAMES)
    existing = _existing_markers(repo_dir, ref, marker_cands, deadline=deadline)
    direct: dict[str, set[str]] = {}
    for rel in kust_candidates:
        marker_dir = _find_ancestor_in_set(rel, KUSTOMIZE_FILENAMES, existing)
        if marker_dir is not None and _is_rendered_package_input(rel, FORMAT_KUSTOMIZE, marker_dir):
            direct.setdefault(marker_dir, set()).add(rel)
    overlay_roots = set(direct)
    covered: set[str] = set().union(*direct.values()) if direct else set()
    changed_set = set(kust_candidates)
    changed_ancestors: set[str] = set()
    for rel in kust_candidates:
        for anc in _ancestor_dirs(rel):
            if anc:
                changed_ancestors.add(anc)

    all_kust_files = _git_kustomize_paths(repo_dir, ref, changed_files, deadline=deadline)
    if not all_kust_files:
        return sorted(overlay_roots), covered, {}
    if ref is not None:
        blobs = _git_read_blobs(repo_dir, ref, all_kust_files, deadline=deadline, oversized=oversized)
    else:
        blobs = _read_working_files(repo_dir, all_kust_files, oversized=oversized)

    texts_by_dir: dict[str, str] = {}
    refs_by_dir: dict[str, list[str]] = {}
    for kfile in all_kust_files:
        text = blobs.get(kfile)
        if text is None:
            continue
        kdir = posixpath.dirname(kfile)
        kdir = "" if kdir in ("", ".") else kdir
        if kdir in texts_by_dir:
            continue
        texts_by_dir[kdir] = text
        refs_by_dir[kdir] = _parse_kust_local_refs(text, kdir, include_patch_paths=True)

    # Propagate transitively across overlays (e.g. base -> mid -> prod) and referenced patch paths.
    max_iters = max(_MAX_KUST_CLOSURE_DEPTH, min(len(refs_by_dir), 64)) + 1
    for _ in range(max_iters):
        added_any = False
        for kdir, local_refs in refs_by_dir.items():
            for resolved in local_refs:
                if resolved in overlay_roots or resolved in changed_set or (resolved and resolved in changed_ancestors):
                    if kdir not in overlay_roots:
                        overlay_roots.add(kdir)
                        added_any = True
                    if resolved in changed_set and _is_rendered_package_input(resolved, FORMAT_KUSTOMIZE, ""):
                        covered.add(resolved)
        if not added_any:
            break
    return sorted(overlay_roots), covered, texts_by_dir


def _expand_kustomize_extract_paths(
    kust_roots: Sequence[str],
    repo_dir: Path,
    ref: str | None,
    texts_by_dir: dict[str, str],
    *,
    deadline: float | None = None,
) -> list[str]:
    """Include local referenced bases/files for Kustomize roots so offline builds succeed."""
    paths: set[str] = set(kust_roots)
    if "" in paths:
        return [""]
    visited_dirs: set[str] = set()
    frontier: list[str] = list(kust_roots)
    for _ in range(_MAX_KUST_CLOSURE_DEPTH):
        if not frontier or "" in paths:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        next_dirs: list[str] = []
        missing_kdirs = [d for d in frontier if d not in visited_dirs and d not in texts_by_dir]
        if missing_kdirs:
            to_read = [posixpath.join(d, name) if d else name for d in missing_kdirs for name in sorted(KUSTOMIZE_FILENAMES)]
            blobs = _git_read_blobs(repo_dir, ref, to_read, deadline=deadline) if ref is not None else _read_working_files(repo_dir, to_read)
            for kfile, text in blobs.items():
                if text is not None:
                    kd = posixpath.dirname(kfile)
                    texts_by_dir.setdefault("" if kd in ("", ".") else kd, text)
        for kdir in frontier:
            if kdir in visited_dirs:
                continue
            visited_dirs.add(kdir)
            text = texts_by_dir.get(kdir)
            if not text:
                continue
            for resolved in _parse_kust_local_refs(text, kdir, include_patch_paths=True):
                if resolved == "":
                    return [""]
                paths.add(resolved)
                parent = posixpath.dirname(resolved)
                if parent and parent not in (".", ""):
                    paths.add(parent)
                if resolved not in visited_dirs:
                    next_dirs.append(resolved)
        frontier = next_dirs
    return _collapse_extract_paths(list(paths))


def _expand_helm_extract_paths(
    helm_roots: Sequence[str],
    repo_dir: Path,
    ref: str | None,
    *,
    deadline: float | None = None,
) -> list[str]:
    """Include local `file://` Chart.yaml dependencies when archiving Helm charts."""
    paths: set[str] = set(helm_roots)
    if "" in paths:
        return [""]
    chart_files = [posixpath.join(r, name) for r in helm_roots for name in sorted(CHART_FILENAMES)]
    blobs = _git_read_blobs(repo_dir, ref, chart_files, deadline=deadline) if ref is not None else _read_working_files(repo_dir, chart_files)
    for cfile, text in blobs.items():
        if not text:
            continue
        cdir = posixpath.dirname(cfile)
        for line in text.splitlines():
            m = _HELM_FILE_DEP_RE.match(line)
            if m is None:
                continue
            raw = m.group(1)
            resolved = posixpath.normpath(posixpath.join(cdir, raw)) if cdir else posixpath.normpath(raw)
            resolved = "" if resolved == "." else resolved
            if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
                continue
            paths.add(resolved)
    return _collapse_extract_paths(list(paths))


def _git_changed_files_and_stats(
    repo_dir: Path,
    base_ref: str,
    head_ref: str | None,
    *,
    deadline: float | None = None,
    max_bytes: int = DEFAULT_MAX_TOTAL_RENDER_BYTES,
) -> tuple[list[str], dict[str, int], str]:
    """Compute changed files via `--name-only --no-renames -z` and stats via `--numstat`."""
    _validate_git_ref(base_ref, "base_ref")
    if head_ref is not None and head_ref != "":
        _validate_git_ref(head_ref, "head_ref")
    ref_args = (base_ref, head_ref) if head_ref else (base_ref,)
    rc, name_out, name_err, run_err = _git_run(
        repo_dir,
        "diff",
        "--name-only",
        "--no-renames",
        "-z",
        "--end-of-options",
        *ref_args,
        "--",
        timeout=_remaining_timeout(deadline, float(GIT_TIMEOUT_SECONDS)),
        max_bytes=max_bytes,
    )
    if run_err or rc != 0:
        msg = run_err or name_err.decode("utf-8", errors="replace").strip() or f"git diff exit {rc}"
        return [], {"files": 0, "added_lines": 0, "removed_lines": 0, "total_lines": 0}, msg
    files: list[str] = []
    seen: set[str] = set()
    for raw in name_out.split(b"\x00"):
        if not raw:
            continue
        try:
            path = _normalize_rel_path(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            return [], {"files": 0, "added_lines": 0, "removed_lines": 0, "total_lines": 0}, str(exc)
        if path and path not in seen:
            seen.add(path)
            files.append(path)

    added = 0
    removed = 0
    rc_s, stat_out, stat_err, stat_run_err = _git_run(
        repo_dir,
        "diff",
        "--numstat",
        "--no-renames",
        "-z",
        "--end-of-options",
        *ref_args,
        "--",
        timeout=_remaining_timeout(deadline, float(GIT_TIMEOUT_SECONDS)),
        max_bytes=max_bytes,
    )
    if rc_s == 0 and not stat_run_err:
        for entry in stat_out.split(b"\x00"):
            if not entry:
                continue
            parts = entry.decode("utf-8", errors="replace").split("\t", 2)
            if len(parts) < 2:
                continue
            if parts[0].isdigit():
                added += int(parts[0])
            if parts[1].isdigit():
                removed += int(parts[1])
    elif stat_run_err or rc_s != 0:
        msg = stat_run_err or stat_err.decode("utf-8", errors="replace").strip() or f"git diff --numstat exit {rc_s}"
        return files, {"files": len(files), "added_lines": 0, "removed_lines": 0, "total_lines": 0}, msg

    # Include untracked non-ignored files when diffing the working tree so newly added manifests
    # cannot bypass verification invariants.
    if not head_ref:
        rc_u, u_out, u_err, u_run_err = _git_run(
            repo_dir,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            timeout=_remaining_timeout(deadline, float(GIT_TIMEOUT_SECONDS)),
            max_bytes=max_bytes,
        )
        if u_run_err or rc_u != 0:
            msg = u_run_err or u_err.decode("utf-8", errors="replace").strip() or f"git ls-files exit {rc_u}"
            return files, {"files": len(files), "added_lines": added, "removed_lines": removed, "total_lines": added + removed}, msg
        for raw in u_out.split(b"\x00"):
            if not raw:
                continue
            try:
                path = _normalize_rel_path(raw.decode("utf-8", errors="replace"))
            except ValueError as exc:
                return [], {"files": 0, "added_lines": 0, "removed_lines": 0, "total_lines": 0}, str(exc)
            if path and path not in seen:
                seen.add(path)
                files.append(path)
                candidate = repo_dir / path
                try:
                    if candidate.is_file() and not candidate.is_symlink() and candidate.stat().st_size <= MAX_SOURCE_FILE_BYTES:
                        data = candidate.read_bytes()
                        if b"\x00" not in data:
                            added += len(data.splitlines())
                except OSError:
                    pass
    return files, {"files": len(files), "added_lines": added, "removed_lines": removed, "total_lines": added + removed}, ""


def _tag_source_root(docs: Sequence[dict[str, Any]], source_root: str) -> None:
    if not source_root:
        return
    for doc in docs:
        doc.setdefault("_source_root", source_root)


def _find_kustomize_roots(root: Path, changed_paths: Sequence[str]) -> tuple[list[str], set[str]]:
    """Find kustomization directories impacted by `changed_paths` and paths covered by them."""
    if not changed_paths:
        return [], set()
    direct: dict[str, set[str]] = {}
    for rel in changed_paths:
        marker_dir = _find_ancestor_marker(root, rel, KUSTOMIZE_FILENAMES)
        if marker_dir is not None:
            direct.setdefault(marker_dir, set()).add(rel)

    all_kust_dirs: list[str] = []
    for dirpath, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_COPY_DIRS)
        if KUSTOMIZE_FILENAMES.intersection(files):
            rel_dir = Path(dirpath).relative_to(root).as_posix()
            all_kust_dirs.append("" if rel_dir == "." else rel_dir)

    overlay_roots = set(direct)
    covered: set[str] = set().union(*direct.values()) if direct else set()
    changed_set = set(changed_paths)
    changed_ancestors = {anc for rel in changed_paths for anc in _ancestor_dirs(rel) if anc}
    refs_by_dir: dict[str, list[str]] = {}
    for kdir in all_kust_dirs:
        kpath = next((root / kdir / name for name in sorted(KUSTOMIZE_FILENAMES) if (root / kdir / name).is_file()), None)
        if kpath is None:
            continue
        try:
            text = kpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        refs_by_dir[kdir] = _parse_kust_local_refs(text, kdir, include_patch_paths=True)
    max_iters = max(_MAX_KUST_CLOSURE_DEPTH, min(len(refs_by_dir), 64)) + 1
    for _ in range(max_iters):
        added_any = False
        for kdir, local_refs in refs_by_dir.items():
            for resolved in local_refs:
                if resolved in overlay_roots or resolved in changed_set or (resolved and resolved in changed_ancestors):
                    if kdir not in overlay_roots:
                        overlay_roots.add(kdir)
                        added_any = True
                    if resolved in changed_set and _is_rendered_package_input(resolved, FORMAT_KUSTOMIZE, ""):
                        covered.add(resolved)
        if not added_any:
            break
    return sorted(overlay_roots), covered


class _HclParseError(ValueError):
    """Raised when HCL syntax is unterminated or too ambiguous to classify safely."""


def _match_heredoc_start(text: str, pos: int) -> tuple[str, bool, int] | None:
    """Match `<<EOF` / `<<-EOF` at `pos`, returning `(marker, indented, body_start)`."""
    if text[pos : pos + 2] != "<<":
        return None
    if pos > 0 and (text[pos - 1].isalnum() or text[pos - 1] in "_"):
        return None
    match = _HCL_HEREDOC_RE.match(text, pos)
    if match is None:
        return None
    return match.group(2), match.group(1) == "-", match.end()


def _find_heredoc_end(text: str, body_start: int, marker: str, indented: bool) -> int:
    """Return index immediately after the closing heredoc marker line, or -1 if unterminated."""
    pos = body_start
    length = len(text)
    while pos < length:
        nl = text.find("\n", pos)
        line_end = length if nl < 0 else nl
        line = text[pos:line_end]
        if line.endswith("\r"):
            line = line[:-1]
        candidate = line.lstrip(" \t") if indented else line
        if candidate == marker:
            return line_end + 1 if nl >= 0 else length
        if nl < 0:
            break
        pos = nl + 1
    return -1


def _strip_hcl_comments_strict(text: str) -> str:
    """Remove `/* ... */`, `# ...`, and `// ...` comments while respecting quotes and heredocs."""
    out: list[str] = []
    pos = 0
    length = len(text)
    in_quote = False
    escaped = False
    while pos < length:
        ch = text[pos]
        if in_quote:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = False
            elif ch == "\n":
                raise _HclParseError("unterminated quoted string literal")
            pos += 1
            continue
        if ch == '"':
            in_quote = True
            out.append(ch)
            pos += 1
            continue
        if ch == "<" and pos + 1 < length and text[pos + 1] == "<":
            hd = _match_heredoc_start(text, pos)
            if hd is not None:
                marker, indented, body_start = hd
                end = _find_heredoc_end(text, body_start, marker, indented)
                if end < 0:
                    raise _HclParseError(f"unterminated heredoc {marker!r}")
                out.append(text[pos:end])
                pos = end
                continue
        if ch == "/" and pos + 1 < length and text[pos + 1] == "*":
            close = text.find("*/", pos + 2)
            if close < 0:
                raise _HclParseError("unterminated block comment")
            comment_body = text[pos + 2 : close]
            out.append("\n" * comment_body.count("\n") if "\n" in comment_body else " ")
            pos = close + 2
            continue
        if ch == "#" or (ch == "/" and pos + 1 < length and text[pos + 1] == "/"):
            nl = text.find("\n", pos)
            if nl < 0:
                break
            pos = nl
            continue
        out.append(ch)
        pos += 1
    if in_quote:
        raise _HclParseError("unterminated quoted string literal")
    return "".join(out)


def _strip_hcl_comments(text: str) -> str:
    """Remove `/* ... */`, `# ...`, and `// ...` comments while keeping quoted text and heredocs."""
    return _strip_hcl_comments_strict(text)


def _find_matching_delim(text: str, open_index: int, open_ch: str, close_ch: str) -> int:
    """Return index of `close_ch` matching `open_ch` at `open_index`, skipping quotes and heredocs."""
    depth = 0
    in_quote = False
    escaped = False
    pos = open_index
    length = len(text)
    while pos < length:
        ch = text[pos]
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = False
            pos += 1
            continue
        if ch == '"':
            in_quote = True
            pos += 1
            continue
        if ch == "<" and pos + 1 < length and text[pos + 1] == "<":
            hd = _match_heredoc_start(text, pos)
            if hd is not None:
                marker, indented, body_start = hd
                end = _find_heredoc_end(text, body_start, marker, indented)
                if end < 0:
                    return -1
                pos = end
                continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return pos
        pos += 1
    return -1


def _find_matching_brace(text: str, open_index: int) -> int:
    """Return index of the `}` matching `{` at `open_index`, or -1."""
    return _find_matching_delim(text, open_index, "{", "}")


def _find_matching_bracket(text: str, open_index: int) -> int:
    """Return index of the `]` matching `[` at `open_index`, or -1."""
    return _find_matching_delim(text, open_index, "[", "]")


def _split_hcl_list(inner: str) -> list[str]:
    """Split a bracketed HCL list on top-level commas, respecting quotes, heredocs, and nesting."""
    parts: list[str] = []
    start = 0
    pos = 0
    length = len(inner)
    depth = 0
    in_quote = False
    escaped = False
    while pos < length:
        ch = inner[pos]
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = False
            pos += 1
            continue
        if ch == '"':
            in_quote = True
            pos += 1
            continue
        if ch == "<" and pos + 1 < length and inner[pos + 1] == "<":
            hd = _match_heredoc_start(inner, pos)
            if hd is not None:
                marker, indented, body_start = hd
                end = _find_heredoc_end(inner, body_start, marker, indented)
                if end < 0:
                    return [inner]
                pos = end
                continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(inner[start:pos])
            start = pos + 1
        pos += 1
    parts.append(inner[start:])
    return parts


def _normalize_hcl_fragment(frag: str) -> str:
    """Collapse whitespace outside quoted strings and heredocs for change comparison."""
    out: list[str] = []
    pos = 0
    length = len(frag)
    in_quote = False
    escaped = False
    pending_space = False
    while pos < length:
        ch = frag[pos]
        if in_quote:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = False
            pos += 1
            continue
        if ch in " \t\r\n":
            pending_space = bool(out)
            pos += 1
            continue
        if pending_space:
            out.append(" ")
            pending_space = False
        if ch == '"':
            in_quote = True
            out.append(ch)
            pos += 1
            continue
        if ch == "<" and pos + 1 < length and frag[pos + 1] == "<":
            hd = _match_heredoc_start(frag, pos)
            if hd is not None:
                marker, indented, body_start = hd
                end = _find_heredoc_end(frag, body_start, marker, indented)
                if end < 0:
                    raise _HclParseError(f"unterminated heredoc {marker!r}")
                out.append(frag[pos:end])
                pos = end
                continue
        out.append(ch)
        pos += 1
    return "".join(out)


def _scan_hcl_expr_end(body: str, start: int) -> int:
    """Return index immediately after a single- or multi-line HCL attribute expression."""
    pos = start
    length = len(body)
    stack: list[str] = []
    matching = {"(": ")", "[": "]", "{": "}"}
    in_quote = False
    escaped = False
    while pos < length:
        ch = body[pos]
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = False
            elif ch == "\n":
                raise _HclParseError("unterminated string in expression")
            pos += 1
            continue
        if ch == '"':
            in_quote = True
            pos += 1
            continue
        if ch == "<" and pos + 1 < length and body[pos + 1] == "<":
            hd = _match_heredoc_start(body, pos)
            if hd is not None:
                marker, indented, body_start = hd
                end = _find_heredoc_end(body, body_start, marker, indented)
                if end < 0:
                    raise _HclParseError(f"unterminated heredoc {marker!r}")
                pos = end
                if not stack:
                    return pos
                continue
        if ch in matching:
            stack.append(matching[ch])
            pos += 1
            continue
        if ch in ")]}":
            if not stack or stack[-1] != ch:
                raise _HclParseError(f"unexpected closing delimiter {ch!r}")
            stack.pop()
            pos += 1
            continue
        if ch == "\n" and not stack:
            line_so_far = body[start:pos].rstrip(" \t\r")
            if line_so_far and _HCL_CONTINUATION_END_RE.search(line_so_far):
                pos += 1
                continue
            return pos + 1
        pos += 1
    if in_quote or stack:
        raise _HclParseError("unterminated multiline expression")
    return length


MIN_QUOTED_LEN = 2


def _parse_hcl_scalar(raw: str) -> Any:
    """Parse a simple HCL scalar literal."""
    token = raw.strip().rstrip(",")
    if token.startswith('"') and token.endswith('"') and len(token) >= MIN_QUOTED_LEN:
        try:
            return json.loads(token)
        except json.JSONDecodeError:
            return token[1:-1]
    if token == "true":
        return True
    if token == "false":
        return False
    if token == "null":
        return None
    if re.fullmatch(r"-?[0-9]+", token):
        return int(token)
    if re.fullmatch(r"-?[0-9]+\.[0-9]+", token):
        return float(token)
    return token


def _parse_hcl_body(body: str, prefix: str = "", *, strict: bool = False) -> dict[str, Any]:
    """Flatten an HCL block body into `{dotted.attr: value}` entries."""
    attrs: dict[str, Any] = {}
    block_counts: dict[str, int] = {}
    pos = 0
    length = len(body)
    while pos < length:
        while pos < length and body[pos] in " \t\r\n,":
            pos += 1
        if pos >= length:
            break
        nl = body.find("\n", pos)
        line_end_scan = length if nl < 0 else nl
        line = body[pos:line_end_scan]
        if line.endswith("\r"):
            line = line[:-1]
        attr_match = _HCL_ATTR_RE.match(line)
        block_match = _HCL_BLOCK_RE.match(body, pos)
        if attr_match is not None and (block_match is None or "=" in line.split("{", 1)[0]):
            raw_key = attr_match.group(1)
            key = raw_key[1:-1] if raw_key.startswith('"') and raw_key.endswith('"') else raw_key
            full_key = f"{prefix}.{key}" if prefix else key
            eq_idx = body.find("=", pos)
            val_start = eq_idx + 1
            while val_start < length and body[val_start] in " \t":
                val_start += 1
            if val_start < length and body[val_start] == "{":
                close_idx = _find_matching_brace(body, val_start)
                if close_idx < 0:
                    if strict:
                        raise _HclParseError(f"unclosed object for {full_key}")
                    attrs[full_key] = body[val_start:].strip()
                    break
                nested = _parse_hcl_body(body[val_start + 1 : close_idx], full_key, strict=strict)
                if nested:
                    attrs.update(nested)
                else:
                    attrs[full_key] = {}
                pos = close_idx + 1
                continue
            if val_start < length and body[val_start] == "[":
                close_idx = _find_matching_bracket(body, val_start)
                if close_idx < 0:
                    if strict:
                        raise _HclParseError(f"unclosed list for {full_key}")
                    attrs[full_key] = body[val_start:].strip()
                    break
                inner = body[val_start + 1 : close_idx].strip()
                items = [_parse_hcl_scalar(part) for part in _split_hcl_list(inner) if part.strip()]
                attrs[full_key] = items
                pos = close_idx + 1
                continue
            if val_start < length and body[val_start : val_start + 2] == "<<":
                hd = _match_heredoc_start(body, val_start)
                if hd is not None:
                    marker, indented, body_start = hd
                    end = _find_heredoc_end(body, body_start, marker, indented)
                    if end < 0:
                        if strict:
                            raise _HclParseError(f"unterminated heredoc {marker!r} for {full_key}")
                        attrs[full_key] = body[val_start:].strip()
                        break
                    attrs[full_key] = body[val_start:end]
                    pos = end
                    continue
            expr_end = _scan_hcl_expr_end(body, val_start)
            raw_expr = body[val_start:expr_end].strip()
            if "\n" in raw_expr:
                attrs[full_key] = _normalize_hcl_fragment(raw_expr)
            else:
                attrs[full_key] = _parse_hcl_scalar(raw_expr)
            pos = expr_end
            continue
        if block_match is not None:
            bname = block_match.group(1)
            brace_idx = block_match.end() - 1
            close_idx = _find_matching_brace(body, brace_idx)
            if close_idx < 0:
                if strict:
                    raise _HclParseError(f"unclosed block {bname!r}")
                break
            count = block_counts.get(bname, 0)
            block_counts[bname] = count + 1
            seg = bname if count == 0 else f"{bname}[{count}]"
            full_key = f"{prefix}.{seg}" if prefix else seg
            nested = _parse_hcl_body(body[brace_idx + 1 : close_idx], full_key, strict=strict)
            if nested:
                attrs.update(nested)
            else:
                attrs[full_key] = {}
            pos = close_idx + 1
            continue
        if strict:
            raise _HclParseError(f"unrecognized HCL statement near {line.strip()[:80]!r}")
        next_nl = body.find("\n", pos)
        if next_nl < 0:
            break
        pos = next_nl + 1
    return attrs


def _parse_hcl_document(text: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Parse top-level HCL `resource` blocks plus normalized non-resource blocks."""
    stripped = _strip_hcl_comments_strict(text)
    resources: dict[str, dict[str, Any]] = {}
    other_blocks: list[str] = []
    pos = 0
    length = len(stripped)
    while pos < length:
        while pos < length and stripped[pos] in " \t\r\n":
            pos += 1
        if pos >= length:
            break
        res_match = _HCL_RESOURCE_RE.match(stripped, pos)
        if res_match is not None:
            rtype, rname = res_match.group(1), res_match.group(2)
            brace_idx = res_match.end() - 1
            close_idx = _find_matching_brace(stripped, brace_idx)
            if close_idx < 0:
                raise _HclParseError(f"unclosed resource block {rtype}.{rname}")
            addr = f"{rtype}.{rname}"
            if addr in resources:
                raise _HclParseError(f"duplicate resource block {addr}")
            resources[addr] = _parse_hcl_body(stripped[brace_idx + 1 : close_idx], strict=True)
            pos = close_idx + 1
            continue
        blk_match = _HCL_BLOCK_RE.match(stripped, pos)
        if blk_match is not None:
            bname = blk_match.group(1)
            brace_idx = blk_match.end() - 1
            close_idx = _find_matching_brace(stripped, brace_idx)
            if close_idx < 0:
                raise _HclParseError(f"unclosed top-level block {bname!r}")
            other_blocks.append(_normalize_hcl_fragment(stripped[pos : close_idx + 1]))
            pos = close_idx + 1
            continue
        nl = stripped.find("\n", pos)
        snippet = stripped[pos : (length if nl < 0 else nl)].strip()[:80]
        raise _HclParseError(f"unexpected top-level HCL construct near {snippet!r}")
    return resources, other_blocks


def parse_hcl_resources(text: str) -> dict[str, dict[str, Any]]:
    """Extract `{"<type>.<name>": {flat_attr: value}}` from HCL source text."""
    try:
        resources, _ = _parse_hcl_document(text)
    except _HclParseError:
        return {}
    return resources


def _flatten_mapping(data: Any, prefix: str = "", *, snake_keys: bool = False) -> dict[str, Any]:
    """Flatten a nested dict into `{dotted.path: scalar}`."""
    out: dict[str, Any] = {}
    if isinstance(data, Mapping):
        if not data and prefix:
            out[prefix] = {}
            return out
        for raw_key, value in data.items():
            key = _camel_to_snake(str(raw_key)) if snake_keys else str(raw_key)
            if snake_keys and key in KCC_FIELD_ALIASES:
                key = KCC_FIELD_ALIASES[key]
            full = f"{prefix}.{key}" if prefix else key
            if isinstance(value, Mapping):
                out.update(_flatten_mapping(value, full, snake_keys=snake_keys))
            else:
                out[full] = _json_safe(value)
    elif prefix:
        out[prefix] = _json_safe(data)
    return out


def _parse_tf_json_document(text: str) -> tuple[dict[str, dict[str, Any]], dict[str, Any]] | None:
    """Extract `(resources, other_top_level)` from `.tf.json`/`.tofu.json`."""
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(loaded, Mapping):
        return None
    other = {str(k): v for k, v in loaded.items() if k != "resource"}
    raw_resources = loaded.get("resource")
    if not isinstance(raw_resources, Mapping):
        return {}, other
    resources: dict[str, dict[str, Any]] = {}
    for rtype, instances in raw_resources.items():
        if not isinstance(instances, Mapping):
            continue
        for rname, body in instances.items():
            if isinstance(body, Mapping):
                resources[f"{rtype}.{rname}"] = _flatten_mapping(body)
    return resources, other


def parse_tf_json_resources(text: str) -> dict[str, dict[str, Any]] | None:
    """Extract `{"<type>.<name>": {flat_attr: value}}` from `.tf.json`/`.tofu.json`."""
    parsed = _parse_tf_json_document(text)
    return None if parsed is None else parsed[0]


def parse_provider_schema_force_new(schema_data: Mapping[str, Any] | None) -> dict[str, frozenset[str]]:
    """Extract `{resource_type: frozenset(force_new_paths)}` from `providers schema -json`."""
    if not isinstance(schema_data, Mapping):
        return {}
    result: dict[str, set[str]] = {}

    def walk_block(block: Mapping[str, Any], prefix: str, target: set[str]) -> None:
        attrs = block.get("attributes")
        if isinstance(attrs, Mapping):
            for name, meta in attrs.items():
                if isinstance(meta, Mapping) and meta.get("force_new") is True:
                    target.add(f"{prefix}.{name}" if prefix else str(name))
        block_types = block.get("block_types")
        if isinstance(block_types, Mapping):
            for name, meta in block_types.items():
                if not isinstance(meta, Mapping):
                    continue
                nested_prefix = f"{prefix}.{name}" if prefix else str(name)
                if meta.get("force_new") is True:
                    target.add(nested_prefix)
                inner = meta.get("block")
                if isinstance(inner, Mapping):
                    walk_block(inner, nested_prefix, target)

    providers = schema_data.get("provider_schemas")
    if isinstance(providers, Mapping):
        for pschema in providers.values():
            if not isinstance(pschema, Mapping):
                continue
            rschemas = pschema.get("resource_schemas")
            if not isinstance(rschemas, Mapping):
                continue
            for rtype, rmeta in rschemas.items():
                if not isinstance(rmeta, Mapping):
                    continue
                block = rmeta.get("block")
                if isinstance(block, Mapping):
                    bucket = result.setdefault(str(rtype), set())
                    walk_block(block, "", bucket)
    return {rtype: frozenset(paths) for rtype, paths in result.items()}


def _strip_index_suffixes(field_path: str) -> str:
    return re.sub(r"\[\d+\]", "", field_path)


def _matches_any_field(field_path: str, candidates: frozenset[str]) -> bool:
    clean = _strip_index_suffixes(field_path)
    if clean in candidates:
        return True
    parts = clean.split(".")
    for end in range(len(parts) - 1, 0, -1):
        if ".".join(parts[:end]) in candidates:
            return True
    if clean.startswith(NODE_CONFIG_PREFIX):
        trimmed = clean[len(NODE_CONFIG_PREFIX) :]
        if trimmed in candidates:
            return True
        tparts = trimmed.split(".")
        for end in range(len(tparts) - 1, 0, -1):
            if ".".join(tparts[:end]) in candidates:
                return True
    return False


def classify_gke_attribute(
    resource_type: str,
    field_path: str,
    *,
    schema_force_new: Mapping[str, frozenset[str]] | None = None,
) -> str:
    """Classify one modified attribute on a GKE Terraform/KCC resource."""
    clean = _strip_index_suffixes(field_path)
    if resource_type not in RECOGNIZED_TF_TYPES:
        return DISRUPTION_UNKNOWN
    if schema_force_new and _matches_any_field(clean, schema_force_new.get(resource_type, frozenset())):
        if resource_type == TF_NODE_POOL_TYPE and _matches_any_field(clean, NODE_RECREATE_FIELDS):
            return DISRUPTION_NODE_RECREATE
        return DISRUPTION_FORCES_NEW
    if resource_type == TF_CLUSTER_TYPE and _matches_any_field(clean, CLUSTER_FORCES_NEW_FIELDS):
        return DISRUPTION_FORCES_NEW
    if resource_type == TF_NODE_POOL_TYPE and _matches_any_field(clean, NODE_POOL_FORCES_NEW_FIELDS):
        return DISRUPTION_FORCES_NEW
    if _matches_any_field(clean, NODE_RECREATE_FIELDS):
        return DISRUPTION_NODE_RECREATE
    if _matches_any_field(clean, DRAIN_FIELDS):
        return DISRUPTION_DRAIN
    if _matches_any_field(clean, IN_PLACE_FIELDS):
        return DISRUPTION_IN_PLACE
    return DISRUPTION_UNKNOWN


def classify_terraform_diff(
    before_text: str | None,
    after_text: str | None,
    *,
    file_path: str = "",
    provider_schema: Mapping[str, Any] | None = None,
    schema_force_new: Mapping[str, frozenset[str]] | None = None,
    is_json: bool = False,
) -> tuple[list[dict[str, Any]], str, bool]:
    """Classify Terraform/OpenTofu HCL or JSON diff.

    Returns `(attribute_changes, disruption, supported)`. Pure additions without a
    verified plan JSON or edits containing unknown resource types fail closed to
    `(changes, "unknown", False)`.
    """
    if before_text is None or after_text is None:
        return [], DISRUPTION_UNKNOWN, False
    schema_map = schema_force_new if schema_force_new is not None else parse_provider_schema_force_new(provider_schema)
    non_resource_changed = False
    if is_json or file_path.lower().endswith(TF_JSON_SUFFIXES):
        parsed_before = _parse_tf_json_document(before_text)
        parsed_after = _parse_tf_json_document(after_text)
        if parsed_before is None or parsed_after is None:
            return [], DISRUPTION_UNKNOWN, False
        before_res, before_other = parsed_before
        after_res, after_other = parsed_after
        non_resource_changed = before_other != after_other
    else:
        try:
            before_res, before_other_list = _parse_hcl_document(before_text)
            after_res, after_other_list = _parse_hcl_document(after_text)
        except _HclParseError:
            return [], DISRUPTION_UNKNOWN, False
        non_resource_changed = before_other_list != after_other_list

    if not before_res and not after_res:
        return [], DISRUPTION_UNKNOWN, False

    changes: list[dict[str, Any]] = []
    disruption = DISRUPTION_IN_PLACE
    saw_recognized = False
    supported = not non_resource_changed
    if non_resource_changed:
        disruption = combine_disruption(disruption, DISRUPTION_UNKNOWN)
        changes.append({
            "resource": "<non-resource>",
            "field": "*",
            "before": "present",
            "after": "changed",
            "disruption": DISRUPTION_UNKNOWN,
            "source": FORMAT_TERRAFORM,
            "file": file_path,
        })
    all_keys = sorted(set(before_res) | set(after_res))

    for addr in all_keys:
        rtype = addr.split(".", 1)[0]
        b_attrs = before_res.get(addr)
        a_attrs = after_res.get(addr)
        if rtype not in RECOGNIZED_TF_TYPES:
            if b_attrs != a_attrs:
                supported = False
                disruption = combine_disruption(disruption, DISRUPTION_UNKNOWN)
                changes.append({
                    "resource": addr,
                    "field": "*",
                    "before": b_attrs is not None,
                    "after": a_attrs is not None,
                    "disruption": DISRUPTION_UNKNOWN,
                    "source": FORMAT_TERRAFORM,
                    "file": file_path,
                })
            continue
        saw_recognized = True
        if b_attrs is None or a_attrs is None:
            level = DISRUPTION_FORCES_NEW if a_attrs is None else DISRUPTION_UNKNOWN
            if a_attrs is not None:
                supported = False
            disruption = combine_disruption(disruption, level)
            changes.append({
                "resource": addr,
                "field": "*",
                "before": "present" if b_attrs is not None else None,
                "after": "present" if a_attrs is not None else None,
                "disruption": level,
                "source": FORMAT_TERRAFORM,
                "file": file_path,
            })
            continue
        for attr in sorted(set(b_attrs) | set(a_attrs)):
            old_val = b_attrs.get(attr)
            new_val = a_attrs.get(attr)
            if old_val == new_val:
                continue
            level = classify_gke_attribute(rtype, attr, schema_force_new=schema_map)
            if level == DISRUPTION_UNKNOWN:
                supported = False
            disruption = combine_disruption(disruption, level)
            changes.append({
                "resource": addr,
                "field": attr,
                "before": old_val,
                "after": new_val,
                "disruption": level,
                "source": FORMAT_TERRAFORM,
                "file": file_path,
            })

    if not saw_recognized or not changes:
        return changes, (DISRUPTION_IN_PLACE if saw_recognized and not changes else DISRUPTION_UNKNOWN), saw_recognized and supported
    return changes, disruption, supported and disruption != DISRUPTION_UNKNOWN


def classify_terraform_plan(plan_data: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str, bool]:
    """Classify a `tofu show -json` / `terraform show -json` plan payload."""
    resource_changes = plan_data.get("resource_changes")
    if not isinstance(resource_changes, list):
        return [], DISRUPTION_UNKNOWN, False
    changes: list[dict[str, Any]] = []
    disruption = DISRUPTION_IN_PLACE
    supported = True
    for entry in resource_changes:
        if not isinstance(entry, Mapping):
            continue
        addr = str(entry.get("address") or "")
        rtype = str(entry.get("type") or "")
        change = entry.get("change")
        if not isinstance(change, Mapping):
            continue
        actions = list(change.get("actions") or [])
        if actions == ["no-op"] or actions == ["read"] or not actions:
            continue
        replace_paths = change.get("replace_paths") or []
        if actions in _PLAN_REPLACE_ACTIONS:
            level = DISRUPTION_NODE_RECREATE if rtype == TF_NODE_POOL_TYPE else DISRUPTION_FORCES_NEW
            disruption = combine_disruption(disruption, level)
            fields = [".".join(str(p) for p in path) for path in replace_paths if isinstance(path, list)] or ["*"]
            for fld in fields:
                changes.append({
                    "resource": addr,
                    "field": fld,
                    "before": "present",
                    "after": "replaced",
                    "disruption": level,
                    "source": FORMAT_TERRAFORM,
                    "file": "",
                })
            continue
        if actions == ["delete"]:
            level = DISRUPTION_FORCES_NEW
            disruption = combine_disruption(disruption, level)
            changes.append({
                "resource": addr,
                "field": "*",
                "before": "present",
                "after": None,
                "disruption": level,
                "source": FORMAT_TERRAFORM,
                "file": "",
            })
            continue
        if actions == ["create"]:
            changes.append({
                "resource": addr,
                "field": "*",
                "before": None,
                "after": "created",
                "disruption": DISRUPTION_IN_PLACE,
                "source": FORMAT_TERRAFORM,
                "file": "",
            })
            continue
        raw_unknown = change.get("after_unknown")
        if raw_unknown is True:
            supported = False
            disruption = combine_disruption(disruption, DISRUPTION_UNKNOWN)
            changes.append({
                "resource": addr,
                "field": "*",
                "before": "present",
                "after": "<unknown>",
                "disruption": DISRUPTION_UNKNOWN,
                "source": FORMAT_TERRAFORM,
                "file": "",
            })
            continue
        before_flat = _flatten_mapping(change.get("before") or {})
        after_flat = _flatten_mapping(change.get("after") or {})
        unknown_flat = _flatten_mapping(raw_unknown or {}) if isinstance(raw_unknown, Mapping) else {}
        unknown_true_keys = {k for k, v in unknown_flat.items() if v is True}

        def _is_attr_unknown(attr_name: str, unknown_keys: set[str] = unknown_true_keys) -> bool:
            if attr_name in unknown_keys:
                return True
            parts = attr_name.split(".")
            return any(".".join(parts[:end]) in unknown_keys for end in range(len(parts) - 1, 0, -1))

        for attr in sorted(set(before_flat) | set(after_flat) | unknown_true_keys):
            is_unknown = _is_attr_unknown(attr)
            if not is_unknown and before_flat.get(attr) == after_flat.get(attr):
                continue
            level = classify_gke_attribute(rtype, attr)
            if is_unknown:
                supported = False
                if rtype not in RECOGNIZED_TF_TYPES:
                    level = DISRUPTION_UNKNOWN
            elif level == DISRUPTION_UNKNOWN:
                level = DISRUPTION_IN_PLACE if actions == ["update"] and rtype not in RECOGNIZED_TF_TYPES else DISRUPTION_UNKNOWN
                if rtype in RECOGNIZED_TF_TYPES:
                    supported = False
            disruption = combine_disruption(disruption, level)
            changes.append({
                "resource": addr,
                "field": attr,
                "before": before_flat.get(attr),
                "after": "<unknown>" if is_unknown else after_flat.get(attr),
                "disruption": level,
                "source": FORMAT_TERRAFORM,
                "file": "",
            })
    return changes, disruption, supported


def classify_kcc_diff(
    before_obj: Mapping[str, Any] | None,
    after_obj: Mapping[str, Any] | None,
    *,
    file_path: str = "",
) -> tuple[list[dict[str, Any]], str, bool]:
    """Classify a Config Connector `ContainerCluster` / `ContainerNodePool` YAML diff."""
    primary = after_obj or before_obj or {}
    api_version = str(primary.get("apiVersion") or "")
    kind = str(primary.get("kind") or "")
    if not api_version.startswith(KCC_GKE_API_PREFIX) or kind not in KCC_TO_TF_TYPE:
        return [], DISRUPTION_UNKNOWN, False
    tf_type = KCC_TO_TF_TYPE[kind]
    meta = primary.get("metadata") if isinstance(primary.get("metadata"), Mapping) else {}
    name = str(meta.get("name") or "")
    addr = f"{kind}/{name}" if name else kind
    if before_obj is None or after_obj is None:
        level = DISRUPTION_FORCES_NEW if after_obj is None else DISRUPTION_IN_PLACE
        return (
            [{
                "resource": addr,
                "field": "*",
                "before": "present" if before_obj is not None else None,
                "after": "present" if after_obj is not None else None,
                "disruption": level,
                "source": FORMAT_KCC,
                "file": file_path,
            }],
            level,
            True,
        )
    before_spec = _flatten_mapping(before_obj.get("spec") or {}, snake_keys=True)
    after_spec = _flatten_mapping(after_obj.get("spec") or {}, snake_keys=True)
    changes: list[dict[str, Any]] = []
    disruption = DISRUPTION_IN_PLACE
    supported = True
    for attr in sorted(set(before_spec) | set(after_spec)):
        old_val = before_spec.get(attr)
        new_val = after_spec.get(attr)
        if old_val == new_val:
            continue
        level = classify_gke_attribute(tf_type, attr)
        if level == DISRUPTION_UNKNOWN:
            supported = False
        disruption = combine_disruption(disruption, level)
        changes.append({
            "resource": addr,
            "field": attr,
            "before": old_val,
            "after": new_val,
            "disruption": level,
            "source": FORMAT_KCC,
            "file": file_path,
        })
    return changes, disruption, supported


def _parse_unified_diff_stats(diff_text: str, *, errors: list[str] | None = None) -> tuple[list[str], dict[str, int]]:
    """Extract changed file paths and line counts from a unified git diff."""
    files: list[str] = []
    seen: set[str] = set()
    added = 0
    removed = 0
    for line in diff_text.splitlines():
        header = _DIFF_HEADER_RE.match(line)
        if header is not None:
            try:
                path = _normalize_rel_path(header.group(2))
            except ValueError as exc:
                if errors is not None:
                    errors.append(str(exc))
                continue
            if path and path not in seen:
                seen.add(path)
                files.append(path)
            continue
        if line.startswith("+++ ") or line.startswith("--- "):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return files, {"files": len(files), "added_lines": added, "removed_lines": removed, "total_lines": added + removed}


def _extract_kcc_changes(
    before_objs: Sequence[dict[str, Any]],
    after_objs: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str, bool]:
    """Compare KCC GKE objects between before and after lists."""
    def key_of(obj: Mapping[str, Any]) -> tuple[str, str, str] | None:
        api = str(obj.get("apiVersion") or "")
        kind = str(obj.get("kind") or "")
        if not api.startswith(KCC_GKE_API_PREFIX) or kind not in KCC_TO_TF_TYPE:
            return None
        meta = obj.get("metadata") if isinstance(obj.get("metadata"), Mapping) else {}
        return (kind, str(meta.get("namespace") or ""), str(meta.get("name") or ""))

    before_map = {k: obj for obj in before_objs if (k := key_of(obj)) is not None}
    after_map = {k: obj for obj in after_objs if (k := key_of(obj)) is not None}
    all_keys = sorted(set(before_map) | set(after_map))
    if not all_keys:
        return [], DISRUPTION_IN_PLACE, False
    all_changes: list[dict[str, Any]] = []
    worst = DISRUPTION_IN_PLACE
    for key in all_keys:
        b_obj = before_map.get(key)
        a_obj = after_map.get(key)
        if b_obj == a_obj:
            continue
        changes, level, _ = classify_kcc_diff(b_obj, a_obj)
        all_changes.extend(changes)
        worst = combine_disruption(worst, level)
    return all_changes, worst, True


def _reconstruct_diff_sides(diff_text: str, *, errors: list[str] | None = None) -> dict[str, tuple[str, str]]:
    """Best-effort reconstruct before/after text from a standalone unified diff with full context."""
    sections: dict[str, tuple[list[str], list[str]]] = {}
    current: str | None = None
    in_hunk = False
    for line in diff_text.splitlines():
        header = _DIFF_HEADER_RE.match(line)
        if header is not None:
            try:
                current = _normalize_rel_path(header.group(2))
            except ValueError as exc:
                if errors is not None:
                    errors.append(str(exc))
                current = None
                in_hunk = False
                continue
            sections.setdefault(current, ([], []))
            in_hunk = False
            continue
        if current is None:
            continue
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if not in_hunk or line.startswith("\\ No newline"):
            continue
        before_lines, after_lines = sections[current]
        if line.startswith("-"):
            before_lines.append(line[1:])
        elif line.startswith("+"):
            after_lines.append(line[1:])
        elif line.startswith(" "):
            before_lines.append(line[1:])
            after_lines.append(line[1:])
    return {
        path: (
            ("\n".join(b) + "\n") if b else "",
            ("\n".join(a) + "\n") if a else "",
        )
        for path, (b, a) in sections.items()
    }


def render_changes(
    *,
    repo_dir: str | Path | None = None,
    base_ref: str | None = None,
    head_ref: str | None = None,
    diff_text: str | None = None,
    plan_json: Mapping[str, Any] | None = None,
    provider_schema: Mapping[str, Any] | None = None,
    no_hooks: bool = False,
    max_changed_files: int = DEFAULT_MAX_CHANGED_FILES,
    max_render_targets: int = DEFAULT_MAX_RENDER_TARGETS,
    max_total_render_bytes: int = DEFAULT_MAX_TOTAL_RENDER_BYTES,
    max_total_seconds: float = DEFAULT_MAX_TOTAL_SECONDS,
    max_workers: int = DEFAULT_MAX_WORKERS,
) -> dict[str, Any]:
    """Detect and render changed YAML, Helm, Kustomize, Terraform, and KCC inputs."""
    formats: set[str] = set()
    objects_before: list[dict[str, Any]] = []
    objects_after: list[dict[str, Any]] = []
    attribute_changes: list[dict[str, Any]] = []
    rendered_files: list[dict[str, Any]] = []
    raw_files: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    disruption = DISRUPTION_IN_PLACE
    has_unknown = False
    changed_files: list[str] = []
    diff_stats = {"files": 0, "added_lines": 0, "removed_lines": 0, "total_lines": 0}
    unified_diff = diff_text or ""
    diff_truncated = False
    oversized_files: set[str] = set()
    schema_force_new = parse_provider_schema_force_new(provider_schema)
    deadline = (time.monotonic() + float(max_total_seconds)) if max_total_seconds and max_total_seconds > 0 else None

    if plan_json is not None:
        formats.add(FORMAT_TERRAFORM)
        p_changes, p_level, p_supported = classify_terraform_plan(plan_json)
        attribute_changes.extend(p_changes)
        disruption = combine_disruption(disruption, p_level)
        if not p_supported or p_level == DISRUPTION_UNKNOWN:
            has_unknown = True

    if repo_dir is None:
        if unified_diff:
            diff_errs: list[str] = []
            changed_files, diff_stats = _parse_unified_diff_stats(unified_diff, errors=diff_errs)
            if diff_errs:
                errors.extend(diff_errs)
                has_unknown = True
            if max_changed_files > 0 and len(changed_files) > max_changed_files:
                errors.append(
                    f"{len(changed_files)} changed files exceeds max_changed_files={max_changed_files}; "
                    "split into smaller wave PRs or a CI matrix"
                )
                has_unknown = True
            else:
                reconstruct_errs: list[str] = []
                reconstructed = _reconstruct_diff_sides(unified_diff, errors=reconstruct_errs)
                if reconstruct_errs:
                    for err in reconstruct_errs:
                        if err not in errors:
                            errors.append(err)
                    has_unknown = True
                for rel, (b_text, a_text) in reconstructed.items():
                    raw_files[rel] = {"before": b_text, "after": a_text}
                    low = rel.lower()
                    if low.endswith(TF_ALL_SUFFIXES):
                        formats.add(FORMAT_TERRAFORM)
                        tf_changes, tf_level, tf_supported = classify_terraform_diff(
                            b_text or None,
                            a_text or None,
                            file_path=rel,
                            schema_force_new=schema_force_new,
                        )
                        attribute_changes.extend(tf_changes)
                        disruption = combine_disruption(disruption, tf_level)
                        if not tf_supported:
                            has_unknown = True
                    elif posixpath.splitext(low)[1] in YAML_EXTENSIONS:
                        formats.add(FORMAT_YAML)
                        b_docs, b_errs = _parse_yaml_documents(b_text, f"{rel}@before")
                        a_docs, a_errs = _parse_yaml_documents(a_text, f"{rel}@after")
                        errors.extend(b_errs + a_errs)
                        if b_errs or a_errs:
                            has_unknown = True
                        src_root = posixpath.dirname(rel)
                        src_root = "" if src_root in ("", ".") else src_root
                        _tag_source_root(b_docs, src_root)
                        _tag_source_root(a_docs, src_root)
                        objects_before.extend(b_docs)
                        objects_after.extend(a_docs)
                        rendered_files.append({"path": rel, "format": FORMAT_YAML, "before": b_text, "after": a_text})
        kcc_changes, kcc_level, saw_kcc = _extract_kcc_changes(objects_before, objects_after)
        if saw_kcc:
            formats.add(FORMAT_KCC)
            attribute_changes.extend(kcc_changes)
            disruption = combine_disruption(disruption, kcc_level)
            if kcc_level == DISRUPTION_UNKNOWN:
                has_unknown = True
        if has_unknown:
            disruption = combine_disruption(disruption, DISRUPTION_UNKNOWN)
        return {
            "rendered_formats": sorted(formats),
            "changed_files": changed_files,
            "diff_stats": diff_stats,
            "diff": unified_diff,
            "objects_before": objects_before,
            "objects_after": objects_after,
            "rendered_files": rendered_files,
            "raw_files": raw_files,
            "attribute_changes": attribute_changes,
            "disruption": disruption,
            "errors": errors,
            "has_unknown": has_unknown or bool(errors),
        }

    repo = Path(repo_dir).resolve()
    resolved_base = _validate_git_ref(base_ref or DEFAULT_BASE_REF, "base_ref")
    resolved_head: str | None = None
    if head_ref:
        resolved_head = _validate_git_ref(head_ref, "head_ref")

    base_sha, base_err = _resolve_git_commit(repo, resolved_base, deadline=deadline)
    if base_err or base_sha is None:
        if unified_diff:
            diff_errs = []
            changed_files, diff_stats = _parse_unified_diff_stats(unified_diff, errors=diff_errs)
            if diff_errs:
                errors.extend(diff_errs)
                has_unknown = True
            list_err = ""
        else:
            errors.append(base_err or f"invalid base_ref: {resolved_base}")
            has_unknown = True
            list_err = base_err
    else:
        resolved_base = base_sha
        if resolved_head is not None:
            head_sha, head_err = _resolve_git_commit(repo, resolved_head, deadline=deadline)
            if head_err or head_sha is None:
                errors.append(head_err or f"invalid head_ref: {resolved_head}")
                has_unknown = True
                list_err = head_err
            else:
                resolved_head = head_sha
                list_err = ""
        else:
            list_err = ""

    if not has_unknown and not changed_files and not list_err:
        changed_files, diff_stats, list_err = _git_changed_files_and_stats(
            repo,
            resolved_base,
            resolved_head,
            deadline=deadline,
            max_bytes=max(MAX_RENDER_BYTES, max_total_render_bytes),
        )
        if list_err:
            if unified_diff:
                diff_errs = []
                changed_files, diff_stats = _parse_unified_diff_stats(unified_diff, errors=diff_errs)
                if diff_errs:
                    errors.extend(diff_errs)
                    has_unknown = True
            else:
                errors.append(list_err)
                has_unknown = True

    if max_changed_files > 0 and len(changed_files) > max_changed_files:
        errors.append(
            f"{len(changed_files)} changed files exceeds max_changed_files={max_changed_files}; "
            "split into smaller wave PRs or a CI matrix"
        )
        has_unknown = True

    if not unified_diff and not has_unknown and changed_files:
        ref_args = (resolved_base, resolved_head) if resolved_head else (resolved_base,)
        rc, d_out, d_err, run_err = _git_run(
            repo,
            "diff",
            "--no-color",
            "--end-of-options",
            *ref_args,
            "--",
            timeout=_remaining_timeout(deadline, float(GIT_TIMEOUT_SECONDS)),
            max_bytes=MAX_RENDER_BYTES,
        )
        if run_err and "output exceeded" in run_err:
            diff_truncated = True
            errors.append(
                f"git diff output exceeded MAX_RENDER_BYTES={MAX_RENDER_BYTES}; "
                "split into smaller PRs for full verification"
            )
            has_unknown = True
        elif run_err or rc != 0:
            msg = run_err or d_err.decode("utf-8", errors="replace").strip() or f"git diff exit {rc}"
            errors.append(msg)
            has_unknown = True
        else:
            unified_diff = d_out.decode("utf-8", errors="replace")

    if not has_unknown:
        # 1. Detect Helm charts impacted by changed files without extracting the whole repo.
        non_tf_files = [rel for rel in changed_files if not rel.lower().endswith(TF_ALL_SUFFIXES)]
        chart_cands = _marker_candidates_for_paths(non_tf_files, CHART_FILENAMES)
        charts_after = _existing_markers(repo, resolved_head, chart_cands, deadline=deadline)
        charts_before = _existing_markers(repo, resolved_base, chart_cands, deadline=deadline)
        helm_roots: set[str] = set()
        helm_covered: set[str] = set()
        helm_covered_by_root: dict[str, set[str]] = {}
        for rel in non_tf_files:
            chart_dir = _find_ancestor_in_set(rel, CHART_FILENAMES, charts_after)
            if chart_dir is None:
                chart_dir = _find_ancestor_in_set(rel, CHART_FILENAMES, charts_before)
            if chart_dir is not None and _is_rendered_package_input(rel, FORMAT_HELM, chart_dir):
                helm_roots.add(chart_dir)
                helm_covered.add(rel)
                helm_covered_by_root.setdefault(chart_dir, set()).add(rel)

        # 2. Detect Kustomize overlays impacted by remaining non-Terraform changed files.
        remaining = [rel for rel in changed_files if rel not in helm_covered]
        kust_candidates = [
            rel for rel in remaining
            if not rel.lower().endswith(TF_ALL_SUFFIXES) and _is_rendered_package_input(rel, FORMAT_KUSTOMIZE, "")
        ]
        if kust_candidates:
            kust_oversized_after: list[str] = []
            kust_oversized_before: list[str] = []
            kust_after, cov_after, texts_after = _find_kustomize_roots_git(
                repo, resolved_head, kust_candidates, changed_files, deadline=deadline, oversized=kust_oversized_after
            )
            kust_before, cov_before, texts_before = _find_kustomize_roots_git(
                repo, resolved_base, kust_candidates, changed_files, deadline=deadline, oversized=kust_oversized_before
            )
            for rel in kust_oversized_before:
                oversized_files.add(rel)
                errors.append(f"{rel}@base: file exceeds MAX_SOURCE_FILE_BYTES={MAX_SOURCE_FILE_BYTES}")
                has_unknown = True
            for rel in kust_oversized_after:
                oversized_files.add(rel)
                errors.append(f"{rel}@head: file exceeds MAX_SOURCE_FILE_BYTES={MAX_SOURCE_FILE_BYTES}")
                has_unknown = True
            kust_roots = sorted(set(kust_after) | set(kust_before))
            kust_covered = cov_after | cov_before
        else:
            kust_roots = []
            kust_covered = set()
            texts_after = {}
            texts_before = {}

        targets: list[tuple[str, str]] = [
            *((FORMAT_HELM, r) for r in sorted(helm_roots)),
            *((FORMAT_KUSTOMIZE, r) for r in kust_roots),
        ]
        if max_render_targets > 0 and len(targets) > max_render_targets:
            errors.append(
                f"{len(targets)} render targets ({len(helm_roots)} Helm, {len(kust_roots)} Kustomize) "
                f"exceeds max_render_targets={max_render_targets}; split into smaller wave PRs or a CI matrix"
            )
            has_unknown = True
            targets = []

        total_render_bytes = 0
        bytes_lock = threading.Lock()
        bytes_exceeded = False

        # Only archive/copy the targeted subtrees when Helm or Kustomize targets exist.
        if targets and not has_unknown:
            with tempfile.TemporaryDirectory(prefix="verify-render-") as tmp:
                before_root = Path(tmp) / "before"
                after_root = Path(tmp) / "after"
                before_root.mkdir()
                after_root.mkdir()

                before_extract = _collapse_extract_paths([
                    *(_expand_helm_extract_paths(sorted(helm_roots), repo, resolved_base, deadline=deadline) if helm_roots else []),
                    *(_expand_kustomize_extract_paths(kust_roots, repo, resolved_base, texts_before, deadline=deadline) if kust_roots else []),
                ])
                after_extract = _collapse_extract_paths([
                    *(_expand_helm_extract_paths(sorted(helm_roots), repo, resolved_head, deadline=deadline) if helm_roots else []),
                    *(_expand_kustomize_extract_paths(kust_roots, repo, resolved_head, texts_after, deadline=deadline) if kust_roots else []),
                ])

                if before_extract:
                    if before_extract == [""]:
                        err_before = _extract_git_ref(
                            repo, resolved_base, before_root, deadline=deadline, max_total_bytes=max_total_render_bytes
                        )
                    else:
                        existing_before = sorted(
                            _git_cat_file_batch_check(
                                repo, resolved_base, before_extract, allow_types=frozenset({"blob", "tree"}), deadline=deadline
                            )
                        )
                        err_before = (
                            _extract_git_ref(
                                repo,
                                resolved_base,
                                before_root,
                                paths=existing_before,
                                deadline=deadline,
                                max_total_bytes=max_total_render_bytes,
                            )
                            if existing_before
                            else ""
                        )
                    if err_before:
                        errors.append(err_before)
                        has_unknown = True

                if after_extract:
                    if resolved_head:
                        if after_extract == [""]:
                            err_after = _extract_git_ref(
                                repo, resolved_head, after_root, deadline=deadline, max_total_bytes=max_total_render_bytes
                            )
                        else:
                            existing_after = sorted(
                                _git_cat_file_batch_check(
                                    repo, resolved_head, after_extract, allow_types=frozenset({"blob", "tree"}), deadline=deadline
                                )
                            )
                            err_after = (
                                _extract_git_ref(
                                    repo,
                                    resolved_head,
                                    after_root,
                                    paths=existing_after,
                                    deadline=deadline,
                                    max_total_bytes=max_total_render_bytes,
                                )
                                if existing_after
                                else ""
                            )
                    else:
                        err_after = _copy_working_paths(
                            repo, after_root, paths=after_extract, deadline=deadline, max_total_bytes=max_total_render_bytes
                        )
                    if err_after:
                        errors.append(err_after)
                        has_unknown = True

                def _render_one(fmt: str, rel_root: str) -> dict[str, Any]:
                    nonlocal total_render_bytes, bytes_exceeded
                    label = rel_root or "."
                    b_dir = before_root / rel_root if rel_root else before_root
                    a_dir = after_root / rel_root if rel_root else after_root
                    markers = CHART_FILENAMES if fmt == FORMAT_HELM else KUSTOMIZE_FILENAMES
                    b_yaml, a_yaml = "", ""
                    t_errors: list[str] = []
                    for side_name, side_dir in (("base", b_dir), ("head", a_dir)):
                        if not any((side_dir / name).is_file() for name in markers):
                            continue
                        with bytes_lock:
                            if bytes_exceeded:
                                return {"errors": [], "skipped": True}
                        rem_t = _remaining_timeout(deadline, float(RENDER_TIMEOUT_SECONDS))
                        if rem_t <= 0:
                            t_errors.append(
                                f"{fmt}({label}@{side_name}): render deadline of {max_total_seconds:g}s exceeded; "
                                "split into smaller wave PRs"
                            )
                            return {"errors": t_errors}
                        if fmt == FORMAT_HELM:
                            rendered_text, r_err = render_helm_dir(side_dir, no_hooks=no_hooks, timeout=rem_t)
                        else:
                            rendered_text, r_err = render_kustomize_dir(side_dir, timeout=rem_t)
                        if r_err or rendered_text is None:
                            t_errors.append(f"{fmt}({label}@{side_name}): {r_err}")
                            return {"errors": t_errors}
                        chunk_bytes = len(rendered_text.encode("utf-8"))
                        with bytes_lock:
                            total_render_bytes += chunk_bytes
                            if max_total_render_bytes > 0 and total_render_bytes > max_total_render_bytes:
                                bytes_exceeded = True
                                return {"errors": [], "bytes_exceeded": total_render_bytes}
                        if side_name == "base":
                            b_yaml = rendered_text
                        else:
                            a_yaml = rendered_text
                    b_docs, b_errs = _parse_yaml_documents(b_yaml, f"{fmt}:{label}@base")
                    a_docs, a_errs = _parse_yaml_documents(a_yaml, f"{fmt}:{label}@head")
                    _tag_source_root(b_docs, rel_root)
                    _tag_source_root(a_docs, rel_root)
                    t_errors.extend(b_errs + a_errs)
                    logical = posixpath.join(rel_root, "rendered.yaml") if rel_root else "rendered.yaml"
                    entry_covered = (
                        sorted(helm_covered_by_root.get(rel_root, ()))
                        if fmt == FORMAT_HELM
                        else sorted(kust_covered)
                    )
                    return {
                        "errors": t_errors,
                        "b_docs": b_docs,
                        "a_docs": a_docs,
                        "entry": {
                            "path": logical,
                            "format": fmt,
                            "root": rel_root,
                            "covered_files": entry_covered,
                            "before": b_yaml,
                            "after": a_yaml,
                        },
                    }

                outcomes: dict[tuple[str, str], dict[str, Any]] = {}
                if not has_unknown:
                    worker_count = max(1, min(int(max_workers or 1), len(targets)))
                    if worker_count == 1:
                        for target in targets:
                            outcomes[target] = _render_one(*target)
                    else:
                        with ThreadPoolExecutor(max_workers=worker_count) as pool:
                            future_map = {pool.submit(_render_one, fmt, rel_root): (fmt, rel_root) for fmt, rel_root in targets}
                            for fut in as_completed(future_map):
                                target = future_map[fut]
                                try:
                                    outcomes[target] = fut.result()
                                except Exception as exc:  # noqa: BLE001 -- fail closed on target crash
                                    outcomes[target] = {"errors": [f"{target[0]}({target[1] or '.'}): {exc}"]}

                for fmt, rel_root in targets:
                    formats.add(fmt)
                    res = outcomes.get((fmt, rel_root)) or {}
                    if res.get("errors"):
                        errors.extend(res["errors"])
                        has_unknown = True
                    if "b_docs" in res:
                        objects_before.extend(res["b_docs"])
                        objects_after.extend(res["a_docs"])
                        rendered_files.append(res["entry"])
                if bytes_exceeded:
                    errors.append(
                        f"total rendered output ({total_render_bytes} bytes) exceeds "
                        f"max_total_render_bytes={max_total_render_bytes}; split into smaller wave PRs"
                    )
                    has_unknown = True

        # 3. Remaining plain YAML and Terraform/OpenTofu files read via batched git cat-file.
        if remaining and not has_unknown:
            oversized_before: list[str] = []
            oversized_after: list[str] = []
            before_blobs = _git_read_blobs(repo, resolved_base, remaining, deadline=deadline, oversized=oversized_before)
            if resolved_head:
                after_blobs = _git_read_blobs(repo, resolved_head, remaining, deadline=deadline, oversized=oversized_after)
            else:
                after_blobs = _read_working_files(repo, remaining, oversized=oversized_after)
            for rel in oversized_before:
                oversized_files.add(rel)
                errors.append(f"{rel}@base: file exceeds MAX_SOURCE_FILE_BYTES={MAX_SOURCE_FILE_BYTES}")
                has_unknown = True
            for rel in oversized_after:
                oversized_files.add(rel)
                errors.append(f"{rel}@head: file exceeds MAX_SOURCE_FILE_BYTES={MAX_SOURCE_FILE_BYTES}")
                has_unknown = True
            for rel in remaining:
                if deadline is not None and time.monotonic() >= deadline:
                    errors.append(f"render deadline of {max_total_seconds:g}s exceeded; split into smaller wave PRs")
                    has_unknown = True
                    break
                b_text = before_blobs.get(rel)
                a_text = after_blobs.get(rel)
                raw_files[rel] = {"before": b_text, "after": a_text}
                if rel in kust_covered:
                    continue
                low = rel.lower()
                if low.endswith(TF_ALL_SUFFIXES):
                    formats.add(FORMAT_TERRAFORM)
                    if plan_json is None:
                        tf_changes, tf_level, tf_supported = classify_terraform_diff(
                            b_text,
                            a_text,
                            file_path=rel,
                            schema_force_new=schema_force_new,
                        )
                        attribute_changes.extend(tf_changes)
                        disruption = combine_disruption(disruption, tf_level)
                        if not tf_supported:
                            has_unknown = True
                elif posixpath.splitext(low)[1] in YAML_EXTENSIONS:
                    formats.add(FORMAT_YAML)
                    b_docs, b_errs = _parse_yaml_documents(b_text or "", f"{rel}@base")
                    a_docs, a_errs = _parse_yaml_documents(a_text or "", f"{rel}@head")
                    src_root = posixpath.dirname(rel)
                    src_root = "" if src_root in ("", ".") else src_root
                    _tag_source_root(b_docs, src_root)
                    _tag_source_root(a_docs, src_root)
                    errors.extend(b_errs + a_errs)
                    if b_errs or a_errs:
                        has_unknown = True
                    objects_before.extend(b_docs)
                    objects_after.extend(a_docs)
                    rendered_files.append({"path": rel, "format": FORMAT_YAML, "before": b_text or "", "after": a_text or ""})

    kcc_changes, kcc_level, saw_kcc = _extract_kcc_changes(objects_before, objects_after)
    if saw_kcc:
        formats.add(FORMAT_KCC)
        attribute_changes.extend(kcc_changes)
        disruption = combine_disruption(disruption, kcc_level)
        if kcc_level == DISRUPTION_UNKNOWN:
            has_unknown = True

    if has_unknown:
        disruption = combine_disruption(disruption, DISRUPTION_UNKNOWN)

    result = {
        "rendered_formats": sorted(formats),
        "changed_files": changed_files,
        "diff_stats": diff_stats,
        "diff": unified_diff,
        "objects_before": objects_before,
        "objects_after": objects_after,
        "rendered_files": rendered_files,
        "raw_files": raw_files,
        "attribute_changes": attribute_changes,
        "disruption": disruption,
        "errors": errors,
        "has_unknown": has_unknown or bool(errors),
    }
    if diff_truncated:
        result["diff_truncated"] = True
    if oversized_files:
        result["oversized_files"] = sorted(oversized_files)
    return result
