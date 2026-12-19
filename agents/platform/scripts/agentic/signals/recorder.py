"""Zero-LLM bounded read-only flight-recorder snapshotter."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import yaml
from agentic.signals.schema import (
    SNAPSHOT_SCHEMA,
    SNAPSHOT_SPEC_SCHEMA,
    SNAPSHOT_STATUS_ERROR,
    SNAPSHOT_STATUS_OK,
    SNAPSHOT_STATUS_SKIPPED,
    SNAPSHOT_STATUS_TIMEOUT,
    SNAPSHOT_STATUS_TRUNCATED,
    compute_snapshot_id,
    normalize_snapshot_target,
    sha256_hex,
    utc_now_iso,
)

BUILTIN_SNAPSHOTS_DIR = Path(__file__).resolve().parent / "snapshots"
YAML_SUFFIX = ".yaml"
SPEC_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
TEMPLATE_VAR_RE = re.compile(r"\{\{([a-z0-9_]+)\}\}")
SAFE_TARGET_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")
SAFE_CONTEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,252}$")

DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_OUTPUT_BYTES = 65536
MAX_OUTPUT_BYTES_CEILING = 1_048_576
DEFAULT_MAX_COMMANDS = 16
MS_PER_SECOND = 1000
EXIT_CODE_UNRUN = -1
JSON_FILE_SUFFIX = ".json"
ATOMIC_TMP_SUFFIX = ".tmp"

BINARY_KUBECTL = "kubectl"
BINARY_GCLOUD = "gcloud"
ALLOWED_BINARIES = frozenset({BINARY_KUBECTL, BINARY_GCLOUD})
ALLOWED_KUBECTL_VERBS = frozenset({"get", "describe", "logs", "top", "events", "version"})
KUBECTL_VERB_GET = "get"
KUBECTL_VERB_LOGS = "logs"

KUBECTL_FORBIDDEN_FLAGS = frozenset(
    {
        "--kubeconfig",
        "--token",
        "--server",
        "-s",
        "--as",
        "--as-group",
        "--as-uid",
        "--client-key",
        "--client-certificate",
        "--certificate-authority",
        "--insecure-skip-tls-verify",
        "--username",
        "-f",
        "--filename",
        "-k",
        "--kustomize",
        "-w",
        "--watch",
        "--watch-only",
        "--follow",
        "--proxy",
    }
)
KUBECTL_VALUE_FLAGS = frozenset(
    {
        "-n",
        "--namespace",
        "-l",
        "--selector",
        "--field-selector",
        "--sort-by",
        "--context",
        "--request-timeout",
        "--timeout",
        "-o",
        "--output",
        "--raw",
        "--subresource",
        "--tail",
        "--since",
        "--since-time",
        "--limit-bytes",
        "-c",
        "--container",
        "--chunk-size",
        "--for",
        "--types",
        "--v",
        "-v",
    }
)
KUBECTL_ALL_NS_FLAGS = frozenset({"-A", "--all-namespaces", "--all-namespaces=true"})
ALL_NS_SHORT = "-A"
OUTPUT_FLAGS = frozenset({"-o", "--output"})
RAW_FLAG = "--raw"
CONTEXT_FLAG = "--context"
SUBRESOURCE_FLAG = "--subresource"
SAFE_CLUSTER_WIDE_OUTPUTS = frozenset({"name", "wide"})
SAFE_CLUSTER_WIDE_PREFIXES = ("jsonpath=", "jsonpath-as-json=", "custom-columns=")
ALL_KINDS_ALIAS = "all"
KIND_SEP = ","
RESOURCE_NAME_SEP = "/"
GROUP_SEP = "."
FLAG_PREFIX = "-"
LONG_FLAG_PREFIX = "--"
FLAG_EQ = "="
SHORT_FLAG_LEN = 2

# Lowercase Kubernetes resource names and subresources whose contents must never
# be read by a zero-LLM snapshot.
BLOCKED_K8S_RESOURCES = frozenset(
    {
        "secret",
        "secrets",
        "secretlist",
        "tokenrequest",
        "tokenrequests",
        "certificatesigningrequest",
        "certificatesigningrequests",
        "csr",
        "csrs",
    }
)
BLOCKED_SUBRESOURCES = frozenset(
    {
        "token",
        "exec",
        "attach",
        "portforward",
        "proxy",
        "ephemeralcontainers",
        "eviction",
    }
)
RAW_PATH_RE = re.compile(
    r"^/(?:api/v1|apis/[a-z0-9.-]+/[a-z0-9]+)(?:/[A-Za-z0-9._~/%-]+)?(?:\?.*)?$"
)
RAW_WHOLE_CLUSTER_RE = re.compile(r"^/(?:api/v1|apis/[^/]+/[^/]+)/([^/?]+)(?:\?|$)")
LIMIT_PARAM = "limit"

ALLOWED_GCLOUD_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("container", "clusters", "describe"),
    ("container", "clusters", "list"),
    ("container", "node-pools", "describe"),
    ("container", "node-pools", "list"),
    ("container", "operations", "describe"),
    ("container", "operations", "list"),
    ("compute", "instances", "describe"),
    ("compute", "instances", "list"),
    ("compute", "instance-groups", "managed", "describe"),
    ("compute", "instance-groups", "managed", "list"),
    ("compute", "operations", "list"),
    ("logging", "read"),
    ("monitoring", "policies", "describe"),
    ("monitoring", "policies", "list"),
    ("version",),
)
GCLOUD_LOGGING_READ = ("logging", "read")
GCLOUD_FORBIDDEN_FLAGS = frozenset(
    {
        "--impersonate-service-account",
        "--account",
        "--configuration",
        "--flags-file",
        "--log-http",
    }
)
GCLOUD_VALUE_FLAGS = frozenset(
    {
        "--project",
        "--zone",
        "--region",
        "--location",
        "--cluster",
        "--format",
        "--filter",
        "--limit",
        "--sort-by",
        "--freshness",
        "--page-size",
        "--billing-project",
    }
)
GCLOUD_LIMIT_FLAG = "--limit"
FORBIDDEN_ARG_CHARS = ("\x00", "\n", "\r")


class SnapshotError(ValueError):
    """Raised when a snapshot spec or target cannot be loaded or validated."""


@dataclass(frozen=True)
class CommandResult:
    """Result returned by a command runner callable."""

    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False


CommandRunner = Callable[[list[str], float], CommandResult]


def _default_runner(argv: list[str], timeout_seconds: float) -> CommandResult:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=False,
            timeout=timeout_seconds,
            check=False,
        )
        return CommandResult(
            exit_code=proc.returncode,
            stdout=proc.stdout or b"",
            stderr=proc.stderr or b"",
        )
    except subprocess.TimeoutExpired as exc:
        partial_out = exc.stdout if isinstance(exc.stdout, bytes) else b""
        partial_err = exc.stderr if isinstance(exc.stderr, bytes) else b""
        return CommandResult(
            exit_code=EXIT_CODE_UNRUN,
            stdout=partial_out,
            stderr=partial_err,
            timed_out=True,
        )


def _search_dirs(extra_dirs: list[Path] | tuple[Path, ...] | None = None) -> list[Path]:
    dirs: list[Path] = []
    if extra_dirs:
        dirs.extend(Path(entry) for entry in extra_dirs)
    dirs.append(BUILTIN_SNAPSHOTS_DIR)
    return dirs


def _read_spec_file(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SnapshotError(f"failed to load snapshot spec {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise SnapshotError(f"snapshot spec {path} must be a YAML mapping")
    schema = raw.get("schema")
    if schema is not None and schema != SNAPSHOT_SPEC_SCHEMA:
        raise SnapshotError(f"snapshot spec {path} has unsupported schema {schema!r}")
    commands = raw.get("commands")
    if not isinstance(commands, list):
        raise SnapshotError(f"snapshot spec {path} must define a commands list")
    return raw


def list_snapshots(
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
) -> list[dict[str, Any]]:
    """Return metadata for every discoverable snapshot spec."""
    seen: dict[str, dict[str, Any]] = {}
    for directory in _search_dirs(extra_dirs):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob(f"*{YAML_SUFFIX}")):
            spec = _read_spec_file(path)
            name = str(spec.get("name") or path.stem)
            if name in seen:
                continue
            seen[name] = {
                "name": name,
                "description": str(spec.get("description", "")),
                "command_count": len(spec.get("commands", [])),
                "timeout_seconds": float(
                    spec.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
                ),
                "max_output_bytes": int(
                    spec.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
                ),
                "path": str(path),
            }
    return [seen[key] for key in sorted(seen)]


def load_snapshot_spec(
    name_or_path: str,
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    """Load a snapshot spec YAML by bare name or explicit file path."""
    candidate = (name_or_path or "").strip()
    if not candidate:
        raise SnapshotError("snapshot spec name is required")
    if "/" in candidate or "\\" in candidate or candidate.endswith(YAML_SUFFIX):
        path = Path(candidate)
        if not path.is_file():
            raise SnapshotError(f"snapshot spec file not found: {candidate}")
        spec = _read_spec_file(path)
        spec.setdefault("name", path.stem)
        return spec
    if not SPEC_NAME_RE.match(candidate):
        raise SnapshotError(f"invalid snapshot spec name: {candidate!r}")
    for directory in _search_dirs(extra_dirs):
        path = directory / f"{candidate}{YAML_SUFFIX}"
        if path.is_file():
            spec = _read_spec_file(path)
            spec.setdefault("name", candidate)
            return spec
    raise SnapshotError(f"unknown snapshot spec: {candidate!r}")


def _flag_name_and_value(token: str, following: str | None) -> tuple[str, str | None, bool]:
    if token.startswith(LONG_FLAG_PREFIX):
        if FLAG_EQ in token:
            name, value = token.split(FLAG_EQ, 1)
            return name, value, False
        return token, following, True
    if len(token) > SHORT_FLAG_LEN:
        return token[:SHORT_FLAG_LEN], token[SHORT_FLAG_LEN:].lstrip(FLAG_EQ), False
    return token, following, True


def _is_blocked_resource(token: str) -> bool:
    for entry in token.split(KIND_SEP):
        head = entry.split(RESOURCE_NAME_SEP, 1)[0].strip().lower()
        base = head.split(GROUP_SEP, 1)[0]
        if head in BLOCKED_K8S_RESOURCES or base in BLOCKED_K8S_RESOURCES:
            return True
    return False


def _validate_raw_url(raw_url: str) -> str | None:
    if not RAW_PATH_RE.match(raw_url):
        return f"disallowed --raw path: {raw_url!r}"
    if ".." in raw_url or "//" in raw_url:
        return "path traversal in --raw URL"
    parsed = urlsplit(raw_url)
    segments = [seg.strip().lower() for seg in parsed.path.split(RESOURCE_NAME_SEP) if seg]
    for seg in segments:
        if seg in BLOCKED_K8S_RESOURCES or seg in BLOCKED_SUBRESOURCES:
            return f"blocked resource segment in --raw URL: {seg!r}"
    if RAW_WHOLE_CLUSTER_RE.match(parsed.path):
        query = parse_qs(parsed.query)
        limits = query.get(LIMIT_PARAM, [])
        if not limits or not any(val.isdigit() and int(val) > 0 for val in limits):
            return "whole-cluster --raw collection must include positive limit="
    return None


def _is_safe_cluster_wide_output(output_val: str | None) -> bool:
    if not output_val:
        return False
    lowered = output_val.strip().lower()
    if lowered in SAFE_CLUSTER_WIDE_OUTPUTS:
        return True
    return lowered.startswith(SAFE_CLUSTER_WIDE_PREFIXES)


def _validate_kubectl(argv: list[str]) -> str | None:
    idx = 1
    verb = ""
    while idx < len(argv):
        token = argv[idx]
        if not token.startswith(FLAG_PREFIX) or token == FLAG_PREFIX:
            verb = token
            idx += 1
            break
        following = argv[idx + 1] if idx + 1 < len(argv) else None
        name, value, consumed = _flag_name_and_value(token, following)
        if name in KUBECTL_FORBIDDEN_FLAGS:
            return f"forbidden kubectl flag: {name}"
        if name == CONTEXT_FLAG and (not value or not SAFE_CONTEXT_RE.match(value)):
            return "invalid kubectl --context value"
        idx += SHORT_FLAG_LEN if consumed and name in KUBECTL_VALUE_FLAGS else 1
    if verb not in ALLOWED_KUBECTL_VERBS:
        return f"kubectl verb {verb!r} is not on the read-only allowlist"

    all_ns = False
    output_val: str | None = None
    raw_url: str | None = None
    positionals: list[str] = []
    while idx < len(argv):
        token = argv[idx]
        following = argv[idx + 1] if idx + 1 < len(argv) else None
        if token in KUBECTL_ALL_NS_FLAGS:
            all_ns = True
            idx += 1
            continue
        if (
            token.startswith(ALL_NS_SHORT)
            and len(token) > SHORT_FLAG_LEN
            and token[SHORT_FLAG_LEN].isalpha()
        ):
            all_ns = True
            token = FLAG_PREFIX + token[SHORT_FLAG_LEN:]
        if token.startswith(FLAG_PREFIX) and token != FLAG_PREFIX:
            name, value, consumed = _flag_name_and_value(token, following)
            if name in KUBECTL_FORBIDDEN_FLAGS:
                return f"forbidden kubectl flag: {name}"
            if verb == KUBECTL_VERB_LOGS and name == "-f":
                return "streaming logs (-f) is forbidden in snapshots"
            if name == SUBRESOURCE_FLAG and value and value.strip().lower() in BLOCKED_SUBRESOURCES:
                return f"blocked kubectl subresource: {value!r}"
            if name in OUTPUT_FLAGS:
                output_val = value
            elif name == RAW_FLAG:
                raw_url = value or ""
            idx += SHORT_FLAG_LEN if consumed and name in KUBECTL_VALUE_FLAGS else 1
            continue
        positionals.append(token)
        idx += 1

    if raw_url is not None:
        if verb != KUBECTL_VERB_GET:
            return "--raw is only permitted with kubectl get"
        return _validate_raw_url(raw_url)

    for pos in positionals:
        if _is_blocked_resource(pos):
            return f"blocked Kubernetes resource: {pos!r}"
        if verb == KUBECTL_VERB_GET and (pos.strip().lower() == ALL_KINDS_ALIAS or KIND_SEP in pos):
            return f"multi-kind or 'all' get is forbidden: {pos!r}"

    if all_ns and verb == KUBECTL_VERB_GET and not _is_safe_cluster_wide_output(output_val):
        return "cluster-wide kubectl get requires an explicit projection (-o name|wide|jsonpath=|custom-columns=)"
    return None


def _validate_gcloud(argv: list[str]) -> str | None:
    positionals: list[str] = []
    has_limit = False
    idx = 1
    while idx < len(argv):
        token = argv[idx]
        if token.startswith(FLAG_PREFIX) and token != FLAG_PREFIX:
            following = argv[idx + 1] if idx + 1 < len(argv) else None
            name, value, consumed = _flag_name_and_value(token, following)
            if name in GCLOUD_FORBIDDEN_FLAGS:
                return f"forbidden gcloud flag: {name}"
            if name == GCLOUD_LIMIT_FLAG and value and value.isdigit() and int(value) > 0:
                has_limit = True
            idx += SHORT_FLAG_LEN if consumed and name in GCLOUD_VALUE_FLAGS else 1
            continue
        positionals.append(token)
        idx += 1
    matched: tuple[str, ...] | None = None
    for prefix in ALLOWED_GCLOUD_PREFIXES:
        if tuple(positionals[: len(prefix)]) == prefix:
            matched = prefix
            break
    if matched is None:
        return "gcloud command is not on the read-only allowlist"
    if matched == GCLOUD_LOGGING_READ and not has_limit:
        return "gcloud logging read must include a positive --limit"
    return None


def validate_command(argv: list[str]) -> str | None:
    """Return a refusal reason if argv violates read-only snapshot policy, else None."""
    if not isinstance(argv, list) or not argv:
        return "command argv must be a non-empty list"
    for arg in argv:
        if not isinstance(arg, str):
            return "command argv entries must be strings"
        if any(bad in arg for bad in FORBIDDEN_ARG_CHARS):
            return "command argument contains forbidden control character"
    binary = argv[0]
    if binary not in ALLOWED_BINARIES:
        return f"binary {binary!r} is not on the snapshot allowlist"
    if binary == BINARY_KUBECTL:
        return _validate_kubectl(argv)
    return _validate_gcloud(argv)


def _render_argv(
    template_argv: list[Any], target: dict[str, str], context: str
) -> tuple[list[str] | None, str]:
    rendered: list[str] = []
    for raw_token in template_argv:
        token = str(raw_token)
        bad_field = ""

        def _replace(match: re.Match[str]) -> str:
            nonlocal bad_field
            field_name = match.group(1)
            val = str(target.get(field_name, "")).strip()
            if not val or not SAFE_TARGET_VALUE_RE.match(val):
                bad_field = field_name
                return ""
            return val

        resolved = TEMPLATE_VAR_RE.sub(_replace, token)
        if bad_field:
            return None, f"unsafe or empty target value for {bad_field!r}"
        rendered.append(resolved)

    if context and rendered and rendered[0] == BINARY_KUBECTL:
        if not SAFE_CONTEXT_RE.match(context):
            return None, f"unsafe kube context {context!r}"
        has_context = any(
            arg == CONTEXT_FLAG or arg.startswith(CONTEXT_FLAG + FLAG_EQ)
            for arg in rendered[1:]
        )
        if not has_context:
            rendered.insert(1, f"{CONTEXT_FLAG}{FLAG_EQ}{context}")
    return rendered, ""


def _skipped_item(name: str, reason: str, command: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "command": command or [],
        "status": SNAPSHOT_STATUS_SKIPPED,
        "exit_code": EXIT_CODE_UNRUN,
        "duration_ms": 0,
        "stdout_sha256": sha256_hex(b""),
        "truncated": False,
        "content": "",
        "error": reason,
    }


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.stem, suffix=ATOMIC_TMP_SUFFIX, dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=False)
            handle.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def capture_snapshot(
    spec_name_or_path: str,
    target: dict[str, Any],
    *,
    signal_id: str = "",
    context: str = "",
    timeout_seconds: float | None = None,
    max_output_bytes: int | None = None,
    output_path: str | Path | None = None,
    snapshot_dir: str | Path | None = None,
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
    runner: CommandRunner | None = None,
    captured_at: str | None = None,
) -> dict[str, Any]:
    """Execute a declarative read-only snapshot spec and return kube-agents.snapshot/v1."""
    if not isinstance(target, dict):
        raise SnapshotError("target must be a JSON object")
    spec = load_snapshot_spec(spec_name_or_path, extra_dirs=extra_dirs)
    spec_name = str(spec.get("name", spec_name_or_path))
    clean_target = normalize_snapshot_target(target)
    stamp = captured_at or utc_now_iso()
    snapshot_id = compute_snapshot_id(spec_name, signal_id, stamp, clean_target)

    base_timeout = float(
        spec.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if timeout_seconds is None
        else timeout_seconds
    )
    base_timeout = max(1.0, min(base_timeout, MAX_TIMEOUT_SECONDS))
    base_max_bytes = int(
        spec.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
        if max_output_bytes is None
        else max_output_bytes
    )
    base_max_bytes = max(1, min(base_max_bytes, MAX_OUTPUT_BYTES_CEILING))
    exec_fn = runner or _default_runner

    items: list[dict[str, Any]] = []
    commands = spec.get("commands", [])[:DEFAULT_MAX_COMMANDS]
    for entry in commands:
        if not isinstance(entry, dict):
            continue
        item_name = str(entry.get("name", "unnamed"))
        required = entry.get("require") or []
        missing = [field for field in required if not clean_target.get(str(field))]
        if missing:
            items.append(
                _skipped_item(
                    item_name,
                    f"missing required target field(s): {', '.join(str(m) for m in missing)}",
                )
            )
            continue
        require_absent = entry.get("require_absent") or []
        present = [field for field in require_absent if clean_target.get(str(field))]
        if present:
            items.append(
                _skipped_item(
                    item_name,
                    f"skipped because target field(s) present: {', '.join(str(p) for p in present)}",
                )
            )
            continue
        template_argv = entry.get("argv")
        if not isinstance(template_argv, list) or not template_argv:
            items.append(_skipped_item(item_name, "command entry has empty argv"))
            continue
        rendered, render_err = _render_argv(template_argv, clean_target, context.strip())
        if render_err or rendered is None:
            items.append(_skipped_item(item_name, render_err))
            continue
        refusal = validate_command(rendered)
        if refusal is not None:
            items.append(
                {
                    "name": item_name,
                    "command": rendered,
                    "status": SNAPSHOT_STATUS_ERROR,
                    "exit_code": EXIT_CODE_UNRUN,
                    "duration_ms": 0,
                    "stdout_sha256": sha256_hex(b""),
                    "truncated": False,
                    "content": "",
                    "error": f"policy refused: {refusal}",
                }
            )
            continue
        item_timeout = min(
            float(entry.get("timeout_seconds", base_timeout)), MAX_TIMEOUT_SECONDS
        )
        item_max_bytes = min(
            int(entry.get("max_output_bytes", base_max_bytes)), MAX_OUTPUT_BYTES_CEILING
        )
        started = time.monotonic()
        try:
            result = exec_fn(rendered, item_timeout)
        except FileNotFoundError:
            duration_ms = int((time.monotonic() - started) * MS_PER_SECOND)
            items.append(
                {
                    "name": item_name,
                    "command": rendered,
                    "status": SNAPSHOT_STATUS_ERROR,
                    "exit_code": EXIT_CODE_UNRUN,
                    "duration_ms": duration_ms,
                    "stdout_sha256": sha256_hex(b""),
                    "truncated": False,
                    "content": "",
                    "error": f"binary not found: {rendered[0]}",
                }
            )
            continue
        duration_ms = int((time.monotonic() - started) * MS_PER_SECOND)
        raw_stdout = result.stdout or b""
        digest = sha256_hex(raw_stdout)
        truncated = len(raw_stdout) > item_max_bytes
        kept_bytes = raw_stdout[:item_max_bytes] if truncated else raw_stdout
        text_out = kept_bytes.decode("utf-8", errors="replace")
        stderr_text = (result.stderr or b"")[:item_max_bytes].decode(
            "utf-8", errors="replace"
        ).strip()
        if result.timed_out:
            status = SNAPSHOT_STATUS_TIMEOUT
            error_msg = stderr_text or f"command timed out after {item_timeout}s"
            content: Any = text_out
        elif result.exit_code != 0:
            status = SNAPSHOT_STATUS_ERROR
            error_msg = stderr_text or f"command exited with status {result.exit_code}"
            content = text_out
        elif truncated:
            status = SNAPSHOT_STATUS_TRUNCATED
            error_msg = f"stdout truncated at {item_max_bytes} bytes"
            content = text_out
        else:
            status = SNAPSHOT_STATUS_OK
            error_msg = ""
            if entry.get("parse_json") and text_out.strip():
                try:
                    content = json.loads(text_out)
                except json.JSONDecodeError:
                    content = text_out
            else:
                content = text_out
        items.append(
            {
                "name": item_name,
                "command": rendered,
                "status": status,
                "exit_code": int(result.exit_code),
                "duration_ms": duration_ms,
                "stdout_sha256": digest,
                "truncated": truncated,
                "content": content,
                "error": error_msg,
            }
        )

    snapshot = {
        "schema": SNAPSHOT_SCHEMA,
        "snapshot_id": snapshot_id,
        "spec_name": spec_name,
        "captured_at": stamp,
        "signal_id": signal_id,
        "target": clean_target,
        "items": items,
    }
    if output_path is not None and str(output_path).strip():
        _atomic_write_json(Path(output_path), snapshot)
    elif snapshot_dir is not None and str(snapshot_dir).strip():
        dest = Path(snapshot_dir) / f"{snapshot_id}{JSON_FILE_SUFFIX}"
        _atomic_write_json(dest, snapshot)
    return snapshot
