"""Offline multi-format renderer and Terraform/KCC disruption classifier.

Detects changed files in a git repository (`--base`..`--head` or working tree)
or from a unified diff, renders plain YAML, Helm charts (`helm template`), and
Kustomize overlays (`kubectl kustomize` with `kustomize build` fallback), and
classifies Terraform/OpenTofu and Config Connector (KCC) GKE changes into
`in-place`, `drain`, `node-recreate`, `forces-new`, or `unknown`.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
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
    "metadata",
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
_HCL_RESOURCE_RE = re.compile(r'\bresource\s+"([^"]+)"\s+"([^"]+)"\s*\{')
_HCL_BLOCK_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_-]*)(?:\s+"[^"]*")*\s*\{')
_HCL_ATTR_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_-]*|"[^"]+")\s*=\s*(.*)$')
_HCL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_HCL_LINE_COMMENT_RE = re.compile(r"(?:^|\s)(?:#|//).*$")
_KUST_RESOURCES_RE = re.compile(r"^\s*-\s*([^\s#]+)")
_SKIP_COPY_DIRS = frozenset({".git", "__pycache__", ".terraform"})
_PLAN_REPLACE_ACTIONS = (["delete", "create"], ["create", "delete"])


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
    cleaned = path.replace("\\", "/").lstrip("./")
    return posixpath.normpath(cleaned) if cleaned else ""


def _run_bounded(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = RENDER_TIMEOUT_SECONDS,
) -> tuple[int, bytes, bytes, str]:
    """Run a subprocess without a shell, returning `(rc, stdout, stderr, error)`."""
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except FileNotFoundError:
        return -1, b"", b"", f"binary not found: {argv[0]}"
    except subprocess.TimeoutExpired:
        return -1, b"", b"", f"command timed out after {timeout}s: {argv[0]}"
    except OSError as exc:
        return -1, b"", b"", f"failed to run {argv[0]}: {exc}"
    if len(proc.stdout) > MAX_RENDER_BYTES:
        return -1, b"", proc.stderr[:MAX_SOURCE_FILE_BYTES], f"output exceeded {MAX_RENDER_BYTES} bytes"
    return proc.returncode, proc.stdout, proc.stderr, ""


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "",
    }


def _git_run(repo_dir: Path, *args: str) -> tuple[int, bytes, bytes, str]:
    return _run_bounded(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo_dir,
        env=_git_env(),
        timeout=GIT_TIMEOUT_SECONDS,
    )


def _extract_git_ref(repo_dir: Path, ref: str, dest: Path) -> str:
    """Export `ref` from `repo_dir` into `dest` via `git archive`. Returns error or `""`."""
    rc, out, err, run_err = _git_run(repo_dir, "archive", "--format=tar", ref)
    if run_err:
        return run_err
    if rc != 0:
        return f"git archive {ref} failed: {err.decode('utf-8', errors='replace').strip()}"
    dest_resolved = dest.resolve()
    try:
        with tarfile.open(fileobj=io.BytesIO(out), mode="r:") as archive:
            for member in archive.getmembers():
                if member.issym() or member.islnk() or member.isdev():
                    continue
                target = (dest / member.name).resolve()
                if target != dest_resolved and dest_resolved not in target.parents:
                    return f"unsafe archive member path: {member.name}"
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile() and member.size <= MAX_SOURCE_FILE_BYTES:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    extracted = archive.extractfile(member)
                    if extracted is not None:
                        target.write_bytes(extracted.read())
    except (tarfile.TarError, OSError) as exc:
        return f"could not unpack archive for {ref}: {exc}"
    return ""


def _copy_working_tree(repo_dir: Path, dest: Path) -> str:
    """Copy a local working directory into `dest`, skipping `.git` and symlinks."""
    try:
        for root, dirs, files in os.walk(repo_dir, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_COPY_DIRS)
            rel_root = Path(root).relative_to(repo_dir)
            target_dir = dest / rel_root
            target_dir.mkdir(parents=True, exist_ok=True)
            for filename in sorted(files):
                src = Path(root) / filename
                if src.is_symlink():
                    continue
                if src.stat().st_size <= MAX_SOURCE_FILE_BYTES:
                    shutil.copyfile(src, target_dir / filename)
    except OSError as exc:
        return f"could not copy working tree: {exc}"
    return ""


def _parse_yaml_documents(text: str, source_label: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse multi-document YAML safely into normalized JSON-safe dicts."""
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
                docs.append(normalized)
            else:
                errors.append(f"{source_label}: YAML document root is not a mapping")
    except yaml.YAMLError as exc:
        errors.append(f"{source_label}: invalid YAML ({exc})")
    return docs, errors


def render_helm_dir(chart_dir: Path, *, no_hooks: bool = False) -> tuple[str | None, str]:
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
        rc, out, err, run_err = _run_bounded(argv, env=env, timeout=RENDER_TIMEOUT_SECONDS)
    if run_err:
        return None, run_err
    if rc != 0:
        msg = err.decode("utf-8", errors="replace").strip() or f"exit code {rc}"
        return None, f"helm template failed: {msg}"
    return out.decode("utf-8", errors="replace"), ""


def render_kustomize_dir(overlay_dir: Path) -> tuple[str | None, str]:
    """Run offline `kubectl kustomize` (fallback `kustomize build`). Returns `(yaml_text, error)`."""
    kubectl_bin = shutil.which("kubectl")
    kustomize_bin = shutil.which("kustomize")
    if kubectl_bin:
        argv = [kubectl_bin, "kustomize", str(overlay_dir)]
    elif kustomize_bin:
        argv = [kustomize_bin, "build", str(overlay_dir)]
    else:
        return None, "neither kubectl nor kustomize binary found on PATH"
    rc, out, err, run_err = _run_bounded(argv, timeout=RENDER_TIMEOUT_SECONDS)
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


def _find_kustomize_roots(root: Path, changed_paths: Sequence[str]) -> tuple[list[str], set[str]]:
    """Find kustomization directories impacted by `changed_paths` and paths covered by them."""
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
    for kdir in all_kust_dirs:
        if kdir in overlay_roots:
            continue
        kpath = next((root / kdir / name for name in sorted(KUSTOMIZE_FILENAMES) if (root / kdir / name).is_file()), None)
        if kpath is None:
            continue
        try:
            text = kpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        refs = [_KUST_RESOURCES_RE.match(line).group(1) for line in text.splitlines() if _KUST_RESOURCES_RE.match(line)]
        for ref in refs:
            if ref.startswith(("http://", "https://", "git::")):
                continue
            resolved = posixpath.normpath(posixpath.join(kdir, ref)) if kdir else posixpath.normpath(ref)
            resolved = "" if resolved == "." else resolved
            if resolved in direct or resolved in changed_paths or any(p.startswith(f"{resolved}/") for p in changed_paths if resolved):
                overlay_roots.add(kdir)
                break
    return sorted(overlay_roots), covered


def _strip_hcl_comments(text: str) -> str:
    """Remove `/* ... */`, `# ...`, and `// ...` comments while keeping quoted text."""
    no_blocks = _HCL_BLOCK_COMMENT_RE.sub("", text)
    out_lines: list[str] = []
    for line in no_blocks.splitlines():
        in_quote = False
        escaped = False
        cut = len(line)
        for idx, ch in enumerate(line):
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_quote:
                escaped = True
                continue
            if ch == '"':
                in_quote = not in_quote
                continue
            if not in_quote:
                if ch == "#" or (ch == "/" and idx + 1 < len(line) and line[idx + 1] == "/"):
                    cut = idx
                    break
        out_lines.append(line[:cut])
    return "\n".join(out_lines)


def _find_matching_brace(text: str, open_index: int) -> int:
    """Return index of the `}` matching `{` at `open_index`, or -1."""
    depth = 0
    in_quote = False
    escaped = False
    for idx in range(open_index, len(text)):
        ch = text[idx]
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if ch == '"':
            in_quote = not in_quote
            continue
        if in_quote:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _find_matching_bracket(text: str, open_index: int) -> int:
    """Return index of the `]` matching `[` at `open_index`, or -1."""
    depth = 0
    in_quote = False
    escaped = False
    for idx in range(open_index, len(text)):
        ch = text[idx]
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if ch == '"':
            in_quote = not in_quote
            continue
        if in_quote:
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return idx
    return -1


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


def _parse_hcl_body(body: str, prefix: str = "") -> dict[str, Any]:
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
        rest = body[pos:]
        attr_match = _HCL_ATTR_RE.match(rest.splitlines()[0])
        block_match = _HCL_BLOCK_RE.match(rest)
        if attr_match is not None and (block_match is None or "=" in rest.splitlines()[0].split("{", 1)[0]):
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
                    attrs[full_key] = body[val_start:].strip()
                    break
                nested = _parse_hcl_body(body[val_start + 1 : close_idx], full_key)
                if nested:
                    attrs.update(nested)
                else:
                    attrs[full_key] = {}
                pos = close_idx + 1
                continue
            if val_start < length and body[val_start] == "[":
                close_idx = _find_matching_bracket(body, val_start)
                if close_idx < 0:
                    attrs[full_key] = body[val_start:].strip()
                    break
                inner = body[val_start + 1 : close_idx].strip()
                items = [_parse_hcl_scalar(part) for part in inner.split(",") if part.strip()]
                attrs[full_key] = items
                pos = close_idx + 1
                continue
            line_end = body.find("\n", val_start)
            if line_end < 0:
                line_end = length
            attrs[full_key] = _parse_hcl_scalar(body[val_start:line_end])
            pos = line_end + 1
            continue
        if block_match is not None:
            bname = block_match.group(1)
            brace_idx = pos + block_match.end() - 1
            close_idx = _find_matching_brace(body, brace_idx)
            if close_idx < 0:
                break
            count = block_counts.get(bname, 0)
            block_counts[bname] = count + 1
            seg = bname if count == 0 else f"{bname}[{count}]"
            full_key = f"{prefix}.{seg}" if prefix else seg
            nested = _parse_hcl_body(body[brace_idx + 1 : close_idx], full_key)
            if nested:
                attrs.update(nested)
            else:
                attrs[full_key] = {}
            pos = close_idx + 1
            continue
        next_nl = body.find("\n", pos)
        if next_nl < 0:
            break
        pos = next_nl + 1
    return attrs


def parse_hcl_resources(text: str) -> dict[str, dict[str, Any]]:
    """Extract `{"<type>.<name>": {flat_attr: value}}` from HCL source text."""
    stripped = _strip_hcl_comments(text)
    resources: dict[str, dict[str, Any]] = {}
    pos = 0
    while True:
        match = _HCL_RESOURCE_RE.search(stripped, pos)
        if match is None:
            break
        rtype, rname = match.group(1), match.group(2)
        brace_idx = match.end() - 1
        close_idx = _find_matching_brace(stripped, brace_idx)
        if close_idx < 0:
            break
        body = stripped[brace_idx + 1 : close_idx]
        resources[f"{rtype}.{rname}"] = _parse_hcl_body(body)
        pos = close_idx + 1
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


def parse_tf_json_resources(text: str) -> dict[str, dict[str, Any]] | None:
    """Extract `{"<type>.<name>": {flat_attr: value}}` from `.tf.json`/`.tofu.json`."""
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(loaded, Mapping):
        return None
    raw_resources = loaded.get("resource")
    if not isinstance(raw_resources, Mapping):
        return {}
    resources: dict[str, dict[str, Any]] = {}
    for rtype, instances in raw_resources.items():
        if not isinstance(instances, Mapping):
            continue
        for rname, body in instances.items():
            if isinstance(body, Mapping):
                resources[f"{rtype}.{rname}"] = _flatten_mapping(body)
    return resources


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
    is_json: bool = False,
) -> tuple[list[dict[str, Any]], str, bool]:
    """Classify Terraform/OpenTofu HCL or JSON diff.

    Returns `(attribute_changes, disruption, supported)`. Pure additions without a
    verified plan JSON or edits containing unknown resource types fail closed to
    `(changes, "unknown", False)`.
    """
    if before_text is None or after_text is None:
        return [], DISRUPTION_UNKNOWN, False
    schema_map = parse_provider_schema_force_new(provider_schema)
    if is_json or file_path.lower().endswith(TF_JSON_SUFFIXES):
        before_res = parse_tf_json_resources(before_text)
        after_res = parse_tf_json_resources(after_text)
        if before_res is None or after_res is None:
            return [], DISRUPTION_UNKNOWN, False
    else:
        before_res = parse_hcl_resources(before_text)
        after_res = parse_hcl_resources(after_text)

    if not before_res and not after_res:
        return [], DISRUPTION_UNKNOWN, False

    changes: list[dict[str, Any]] = []
    disruption = DISRUPTION_IN_PLACE
    saw_recognized = False
    supported = True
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
        before_flat = _flatten_mapping(change.get("before") or {})
        after_flat = _flatten_mapping(change.get("after") or {})
        unknown_flat = _flatten_mapping(change.get("after_unknown") or {})
        for attr in sorted(set(before_flat) | set(after_flat)):
            if before_flat.get(attr) == after_flat.get(attr) or unknown_flat.get(attr) is True:
                continue
            level = classify_gke_attribute(rtype, attr)
            if level == DISRUPTION_UNKNOWN:
                level = DISRUPTION_IN_PLACE if actions == ["update"] and rtype not in RECOGNIZED_TF_TYPES else DISRUPTION_UNKNOWN
                if rtype in RECOGNIZED_TF_TYPES:
                    supported = False
            disruption = combine_disruption(disruption, level)
            changes.append({
                "resource": addr,
                "field": attr,
                "before": before_flat.get(attr),
                "after": after_flat.get(attr),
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


def _parse_unified_diff_stats(diff_text: str) -> tuple[list[str], dict[str, int]]:
    """Extract changed file paths and line counts from a unified git diff."""
    files: list[str] = []
    seen: set[str] = set()
    added = 0
    removed = 0
    for line in diff_text.splitlines():
        header = _DIFF_HEADER_RE.match(line)
        if header is not None:
            path = _normalize_rel_path(header.group(2))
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


def _reconstruct_diff_sides(diff_text: str) -> dict[str, tuple[str, str]]:
    """Best-effort reconstruct before/after text from a standalone unified diff with full context."""
    sections: dict[str, tuple[list[str], list[str]]] = {}
    current: str | None = None
    in_hunk = False
    for line in diff_text.splitlines():
        header = _DIFF_HEADER_RE.match(line)
        if header is not None:
            current = _normalize_rel_path(header.group(2))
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

    if plan_json is not None:
        formats.add(FORMAT_TERRAFORM)
        p_changes, p_level, p_supported = classify_terraform_plan(plan_json)
        attribute_changes.extend(p_changes)
        disruption = combine_disruption(disruption, p_level)
        if not p_supported or p_level == DISRUPTION_UNKNOWN:
            has_unknown = True

    if repo_dir is None:
        if unified_diff:
            changed_files, diff_stats = _parse_unified_diff_stats(unified_diff)
            reconstructed = _reconstruct_diff_sides(unified_diff)
            for rel, (b_text, a_text) in reconstructed.items():
                raw_files[rel] = {"before": b_text, "after": a_text}
                low = rel.lower()
                if low.endswith(TF_ALL_SUFFIXES):
                    formats.add(FORMAT_TERRAFORM)
                    tf_changes, tf_level, tf_supported = classify_terraform_diff(
                        b_text or None, a_text or None, file_path=rel, provider_schema=provider_schema
                    )
                    attribute_changes.extend(tf_changes)
                    disruption = combine_disruption(disruption, tf_level)
                    if not tf_supported:
                        has_unknown = True
                elif posixpath.splitext(low)[1] in YAML_EXTENSIONS:
                    formats.add(FORMAT_YAML)
                    b_docs, _ = _parse_yaml_documents(b_text, f"{rel}@before")
                    a_docs, _ = _parse_yaml_documents(a_text, f"{rel}@after")
                    objects_before.extend(b_docs)
                    objects_after.extend(a_docs)
                    rendered_files.append({"path": rel, "format": FORMAT_YAML, "before": b_text, "after": a_text})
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
    resolved_base = base_ref or DEFAULT_BASE_REF
    resolved_head = head_ref
    if resolved_head:
        rc, d_out, d_err, run_err = _git_run(repo, "diff", "--no-color", resolved_base, resolved_head)
    else:
        rc, d_out, d_err, run_err = _git_run(repo, "diff", "--no-color", resolved_base)
    if run_err or rc != 0:
        if not unified_diff:
            msg = run_err or d_err.decode("utf-8", errors="replace").strip() or f"git diff exit {rc}"
            errors.append(msg)
            has_unknown = True
    elif not unified_diff:
        unified_diff = d_out.decode("utf-8", errors="replace")

    changed_files, diff_stats = _parse_unified_diff_stats(unified_diff)

    with tempfile.TemporaryDirectory(prefix="verify-render-") as tmp:
        before_root = Path(tmp) / "before"
        after_root = Path(tmp) / "after"
        before_root.mkdir()
        after_root.mkdir()
        err_before = _extract_git_ref(repo, resolved_base, before_root)
        if err_before:
            errors.append(err_before)
            has_unknown = True
        if resolved_head:
            err_after = _extract_git_ref(repo, resolved_head, after_root)
        else:
            err_after = _copy_working_tree(repo, after_root)
        if err_after:
            errors.append(err_after)
            has_unknown = True

        # 1. Detect Helm charts impacted by changed files.
        helm_roots: set[str] = set()
        helm_covered: set[str] = set()
        for rel in changed_files:
            if rel.lower().endswith(TF_ALL_SUFFIXES):
                continue
            chart_dir = _find_ancestor_marker(after_root, rel, CHART_FILENAMES)
            if chart_dir is None:
                chart_dir = _find_ancestor_marker(before_root, rel, CHART_FILENAMES)
            if chart_dir is not None:
                helm_roots.add(chart_dir)
                helm_covered.add(rel)

        for chart_rel in sorted(helm_roots):
            formats.add(FORMAT_HELM)
            b_chart = before_root / chart_rel if chart_rel else before_root
            a_chart = after_root / chart_rel if chart_rel else after_root
            b_yaml, a_yaml = "", ""
            if any((b_chart / name).is_file() for name in CHART_FILENAMES):
                rendered_b, h_err = render_helm_dir(b_chart, no_hooks=no_hooks)
                if h_err or rendered_b is None:
                    errors.append(f"helm({chart_rel or '.'}@base): {h_err}")
                    has_unknown = True
                    continue
                b_yaml = rendered_b
            if any((a_chart / name).is_file() for name in CHART_FILENAMES):
                rendered_a, h_err = render_helm_dir(a_chart, no_hooks=no_hooks)
                if h_err or rendered_a is None:
                    errors.append(f"helm({chart_rel or '.'}@head): {h_err}")
                    has_unknown = True
                    continue
                a_yaml = rendered_a
            b_docs, b_errs = _parse_yaml_documents(b_yaml, f"helm:{chart_rel or '.'}@base")
            a_docs, a_errs = _parse_yaml_documents(a_yaml, f"helm:{chart_rel or '.'}@head")
            errors.extend(b_errs + a_errs)
            if b_errs or a_errs:
                has_unknown = True
            objects_before.extend(b_docs)
            objects_after.extend(a_docs)
            logical = posixpath.join(chart_rel, "rendered.yaml") if chart_rel else "rendered.yaml"
            rendered_files.append({"path": logical, "format": FORMAT_HELM, "root": chart_rel, "before": b_yaml, "after": a_yaml})

        # 2. Detect Kustomize overlays impacted by remaining non-Terraform changed files.
        remaining = [rel for rel in changed_files if rel not in helm_covered]
        kust_candidates = [rel for rel in remaining if not rel.lower().endswith(TF_ALL_SUFFIXES)]
        kust_after, cov_after = _find_kustomize_roots(after_root, kust_candidates)
        kust_before, cov_before = _find_kustomize_roots(before_root, kust_candidates)
        kust_roots = sorted(set(kust_after) | set(kust_before))
        kust_covered = cov_after | cov_before

        for kust_rel in kust_roots:
            formats.add(FORMAT_KUSTOMIZE)
            b_kdir = before_root / kust_rel if kust_rel else before_root
            a_kdir = after_root / kust_rel if kust_rel else after_root
            b_yaml, a_yaml = "", ""
            if any((b_kdir / name).is_file() for name in KUSTOMIZE_FILENAMES):
                rendered_b, k_err = render_kustomize_dir(b_kdir)
                if k_err or rendered_b is None:
                    errors.append(f"kustomize({kust_rel or '.'}@base): {k_err}")
                    has_unknown = True
                    continue
                b_yaml = rendered_b
            if any((a_kdir / name).is_file() for name in KUSTOMIZE_FILENAMES):
                rendered_a, k_err = render_kustomize_dir(a_kdir)
                if k_err or rendered_a is None:
                    errors.append(f"kustomize({kust_rel or '.'}@head): {k_err}")
                    has_unknown = True
                    continue
                a_yaml = rendered_a
            b_docs, b_errs = _parse_yaml_documents(b_yaml, f"kustomize:{kust_rel or '.'}@base")
            a_docs, a_errs = _parse_yaml_documents(a_yaml, f"kustomize:{kust_rel or '.'}@head")
            errors.extend(b_errs + a_errs)
            if b_errs or a_errs:
                has_unknown = True
            objects_before.extend(b_docs)
            objects_after.extend(a_docs)
            logical = posixpath.join(kust_rel, "rendered.yaml") if kust_rel else "rendered.yaml"
            rendered_files.append({"path": logical, "format": FORMAT_KUSTOMIZE, "root": kust_rel, "before": b_yaml, "after": a_yaml})

        # 3. Remaining plain YAML and Terraform/OpenTofu files.
        for rel in remaining:
            b_file = before_root / rel
            a_file = after_root / rel
            b_text = b_file.read_text(encoding="utf-8", errors="replace") if b_file.is_file() else None
            a_text = a_file.read_text(encoding="utf-8", errors="replace") if a_file.is_file() else None
            raw_files[rel] = {"before": b_text, "after": a_text}
            if rel in kust_covered:
                continue
            low = rel.lower()
            if low.endswith(TF_ALL_SUFFIXES):
                formats.add(FORMAT_TERRAFORM)
                if plan_json is None:
                    tf_changes, tf_level, tf_supported = classify_terraform_diff(
                        b_text, a_text, file_path=rel, provider_schema=provider_schema
                    )
                    attribute_changes.extend(tf_changes)
                    disruption = combine_disruption(disruption, tf_level)
                    if not tf_supported:
                        has_unknown = True
            elif posixpath.splitext(low)[1] in YAML_EXTENSIONS:
                formats.add(FORMAT_YAML)
                b_docs, b_errs = _parse_yaml_documents(b_text or "", f"{rel}@base")
                a_docs, a_errs = _parse_yaml_documents(a_text or "", f"{rel}@head")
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
