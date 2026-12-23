"""Zero-LLM bounded read-only flight-recorder snapshotter."""

from __future__ import annotations

import json
import os
import posixpath
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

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
SPEC_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\Z")
TEMPLATE_VAR_RE = re.compile(r"\{\{([a-z0-9_]+)\}\}")
SAFE_TARGET_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")
SAFE_CONTEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,252}$")

DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_TIMEOUT_SECONDS = 120.0
DEFAULT_TOTAL_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_OUTPUT_BYTES = 65536
MAX_OUTPUT_BYTES_CEILING = 1_048_576
DEFAULT_MAX_COMMANDS = 16
DEFAULT_MAX_CONCURRENT_SNAPSHOTS = 4
DEFAULT_SNAPSHOT_COMMAND_WORKERS = 3
DEFAULT_SNAPSHOT_DIR_MAX_FILES = 1000
DEFAULT_SNAPSHOT_DIR_MAX_BYTES = 256 * 1024 * 1024
DEFAULT_SNAPSHOT_DIR_TTL_SECONDS = 86400
DEFAULT_SNAPSHOT_TMP_TTL_SECONDS = 300
DEFAULT_SNAPSHOT_PRUNE_INTERVAL_SECONDS = 60.0
STREAM_READ_CHUNK_BYTES = 8192
MS_PER_SECOND = 1000
EXIT_CODE_UNRUN = -1
JSON_FILE_SUFFIX = ".json"
ATOMIC_TMP_SUFFIX = ".tmp"

_SNAPSHOT_SEM_LOCK = threading.Lock()
_SNAPSHOT_SEM_LIMIT = DEFAULT_MAX_CONCURRENT_SNAPSHOTS
_SNAPSHOT_SEMAPHORE = threading.BoundedSemaphore(DEFAULT_MAX_CONCURRENT_SNAPSHOTS)
_SNAPSHOT_PRUNE_LOCK = threading.Lock()
_SNAPSHOT_LAST_PRUNE: dict[str, float] = {}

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
        "--password",
        "--log-file",
        "--log-dir",
        "--log-file-max-size",
        "--alsologtostderr",
        "--add-dir-header",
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
ALL_NS_LONG_FLAG = "--all-namespaces"
ALL_NS_SHORT = "-A"
ALL_NS_FALSY_VALUES = frozenset({"false", "0", "f", "no"})
VERBOSITY_FLAGS = frozenset({"-v", "--v"})
MAX_KUBECTL_VERBOSITY = 5
MAX_RAW_UNQUOTE_PASSES = 5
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
        "log",
        "logs",
    }
)
RAW_PATH_RE = re.compile(
    r"^/(?:api/v1|apis/[a-z0-9.-]+/[a-z0-9]+)(?:/[A-Za-z0-9._~/-]+)?\Z"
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
    truncated_early: bool = False


CommandRunner = Callable[[list[str], float], CommandResult]


def command_runner_from_sandbox_exec(
    exec_fn: Callable[..., subprocess.CompletedProcess[Any]],
    *,
    max_output_bytes: int = MAX_OUTPUT_BYTES_CEILING,
    principal: str | None = None,
) -> CommandRunner:
    """Adapt sandbox_exec.run into a CommandRunner for validated snapshot commands."""
    cap = max(1, int(max_output_bytes))

    def _run(argv: list[str], timeout_seconds: float) -> CommandResult:
        kwargs: dict[str, Any] = {
            "timeout": max(0.05, float(timeout_seconds)),
            "errors": "replace",
        }
        if principal is not None:
            kwargs["principal"] = principal
        try:
            completed = exec_fn(argv, **kwargs)
        except subprocess.TimeoutExpired as exc:
            out_raw = exc.stdout or b""
            err_raw = exc.stderr or b""
            out_b = out_raw.encode("utf-8", errors="replace") if isinstance(out_raw, str) else bytes(out_raw)
            err_b = err_raw.encode("utf-8", errors="replace") if isinstance(err_raw, str) else bytes(err_raw)
            return CommandResult(
                exit_code=EXIT_CODE_UNRUN,
                stdout=out_b[: cap + 1],
                stderr=err_b[: cap + 1],
                timed_out=True,
                truncated_early=len(out_b) > cap,
            )
        except FileNotFoundError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            return CommandResult(
                exit_code=EXIT_CODE_UNRUN,
                stdout=b"",
                stderr=str(exc).encode("utf-8", errors="replace")[: cap + 1],
            )
        raw_out = completed.stdout or b""
        raw_err = completed.stderr or b""
        out_bytes = raw_out.encode("utf-8", errors="replace") if isinstance(raw_out, str) else bytes(raw_out)
        err_bytes = raw_err.encode("utf-8", errors="replace") if isinstance(raw_err, str) else bytes(raw_err)
        truncated = len(out_bytes) > cap
        return CommandResult(
            exit_code=int(completed.returncode),
            stdout=out_bytes[: cap + 1] if truncated else out_bytes,
            stderr=err_bytes[: cap + 1],
            timed_out=False,
            truncated_early=truncated,
        )

    return _run


def _get_snapshot_semaphore(max_concurrent_snapshots: int | None = None) -> threading.BoundedSemaphore:
    global _SNAPSHOT_SEM_LIMIT, _SNAPSHOT_SEMAPHORE
    with _SNAPSHOT_SEM_LOCK:
        if max_concurrent_snapshots is not None:
            limit = max(1, int(max_concurrent_snapshots))
            if limit != _SNAPSHOT_SEM_LIMIT:
                _SNAPSHOT_SEM_LIMIT = limit
                _SNAPSHOT_SEMAPHORE = threading.BoundedSemaphore(limit)
        return _SNAPSHOT_SEMAPHORE


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (OSError, AttributeError):
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, AttributeError):
            try:
                proc.kill()
            except OSError:
                return
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass


def _streaming_runner(
    argv: list[str], timeout_seconds: float, max_output_bytes: int
) -> CommandResult:
    """Run argv via Popen, reading stdout up to max_output_bytes + 1 then terminating."""
    read_cap = max(1, int(max_output_bytes)) + 1
    err_cap = read_cap
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    out_buf = bytearray()
    err_buf = bytearray()
    truncated_early = threading.Event()
    terminate_lock = threading.Lock()

    def _stop_proc() -> None:
        with terminate_lock:
            _terminate_process(proc)

    def _drain_stdout() -> None:
        stream = proc.stdout
        if stream is None:
            return
        try:
            while len(out_buf) < read_cap:
                want = min(STREAM_READ_CHUNK_BYTES, read_cap - len(out_buf))
                chunk = stream.read(want)
                if not chunk:
                    break
                out_buf.extend(chunk)
            if len(out_buf) >= read_cap:
                truncated_early.set()
                try:
                    stream.close()
                except OSError:
                    pass
                _stop_proc()
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _drain_stderr() -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(STREAM_READ_CHUNK_BYTES)
                if not chunk:
                    break
                if len(err_buf) < err_cap:
                    err_buf.extend(chunk[: err_cap - len(err_buf)])
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    t_out = threading.Thread(target=_drain_stdout, daemon=True)
    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + max(0.05, float(timeout_seconds))
    timed_out = False
    try:
        remaining = max(0.0, deadline - time.monotonic())
        t_out.join(timeout=remaining)
        if t_out.is_alive():
            timed_out = True
            _stop_proc()
            t_out.join(timeout=0.5)
        if not timed_out and not truncated_early.is_set():
            remaining = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True
                _stop_proc()
        elif truncated_early.is_set():
            _stop_proc()
    finally:
        if proc.poll() is None:
            _stop_proc()
        t_err.join(timeout=0.5)
        t_out.join(timeout=0.2)

    exit_code = EXIT_CODE_UNRUN if timed_out else (proc.returncode if proc.returncode is not None else EXIT_CODE_UNRUN)
    return CommandResult(
        exit_code=exit_code,
        stdout=bytes(out_buf),
        stderr=bytes(err_buf),
        timed_out=timed_out,
        truncated_early=truncated_early.is_set() and not timed_out,
    )


def _default_runner(argv: list[str], timeout_seconds: float) -> CommandResult:
    return _streaming_runner(argv, timeout_seconds, MAX_OUTPUT_BYTES_CEILING)


def _search_dirs(extra_dirs: list[Path] | tuple[Path, ...] | None = None) -> list[Path]:
    dirs: list[Path] = []
    if extra_dirs:
        dirs.extend(Path(entry) for entry in extra_dirs)
    dirs.append(BUILTIN_SNAPSHOTS_DIR)
    return dirs


def _read_spec_file(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SnapshotError(f"failed to read snapshot spec {path.name!r}") from exc
    except yaml.YAMLError as exc:
        raise SnapshotError(f"failed to parse snapshot spec {path.name!r}: invalid YAML") from exc
    if not isinstance(raw, dict):
        raise SnapshotError(f"snapshot spec {path.name!r} must be a YAML mapping")
    schema = raw.get("schema")
    if schema is not None and schema != SNAPSHOT_SPEC_SCHEMA:
        raise SnapshotError(f"snapshot spec {path.name!r} has unsupported schema")
    commands = raw.get("commands")
    if not isinstance(commands, list):
        raise SnapshotError(f"snapshot spec {path.name!r} must define a commands list")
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


def resolve_snapshot_spec_path(
    name_or_path: str,
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
    *,
    allow_path: bool = False,
) -> Path:
    """Resolve a snapshot spec bare name (or explicit file path when allow_path=True)."""
    candidate = (name_or_path or "").strip()
    if not candidate:
        raise SnapshotError("snapshot spec name is required")
    is_path_like = (
        "/" in candidate
        or "\\" in candidate
        or ".." in candidate
        or candidate.endswith(YAML_SUFFIX)
    )
    if is_path_like:
        if not allow_path:
            raise SnapshotError("invalid snapshot spec name")
        path = Path(candidate)
        if not path.is_file():
            raise SnapshotError(f"snapshot spec file not found: {path.name!r}")
        return path
    if not SPEC_NAME_RE.match(candidate):
        raise SnapshotError("invalid snapshot spec name")
    for directory in _search_dirs(extra_dirs):
        if not directory.is_dir():
            continue
        root_resolved = directory.resolve()
        path = directory / f"{candidate}{YAML_SUFFIX}"
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(root_resolved) and resolved.is_file():
            return resolved
    raise SnapshotError(f"unknown snapshot spec: {candidate!r}")


def load_snapshot_spec(
    name_or_path: str,
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
    *,
    allow_path: bool = False,
) -> dict[str, Any]:
    """Load a snapshot spec YAML by bare name (or explicit file path when allow_path=True)."""
    path = resolve_snapshot_spec_path(name_or_path, extra_dirs=extra_dirs, allow_path=allow_path)
    candidate = (name_or_path or "").strip()
    spec = _read_spec_file(path)
    default_name = (
        path.stem
        if (
            allow_path
            and (
                "/" in candidate
                or "\\" in candidate
                or candidate.endswith(YAML_SUFFIX)
            )
        )
        else candidate
    )
    spec.setdefault("name", default_name)
    return spec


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


def _iter_unquote(text: str) -> str:
    current = text
    for _ in range(MAX_RAW_UNQUOTE_PASSES):
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    return current


def _validate_raw_url(raw_url: str) -> str | None:
    if not raw_url or any(bad in raw_url for bad in FORBIDDEN_ARG_CHARS):
        return "disallowed --raw path"
    parsed = urlsplit(raw_url)
    if parsed.scheme or parsed.netloc or parsed.fragment:
        return "disallowed --raw URL component"
    decoded_path = _iter_unquote(parsed.path)
    if "%" in decoded_path:
        return "percent-encoding is not permitted in --raw path"
    if any(bad in decoded_path for bad in FORBIDDEN_ARG_CHARS) or "\\" in decoded_path:
        return "disallowed character in --raw path"
    if ";" in decoded_path:
        return "matrix parameters are not permitted in --raw path"
    if ".." in decoded_path or "//" in decoded_path:
        return "path traversal in --raw URL"
    raw_segments = [seg.strip().lower() for seg in decoded_path.split(RESOURCE_NAME_SEP) if seg]
    if any(seg in (".", "..") for seg in raw_segments):
        return "path traversal in --raw URL"
    normalized_path = posixpath.normpath(decoded_path)
    if not RAW_PATH_RE.match(decoded_path) or not RAW_PATH_RE.match(normalized_path):
        return f"disallowed --raw path: {raw_url!r}"
    norm_segments = [seg.strip().lower() for seg in normalized_path.split(RESOURCE_NAME_SEP) if seg]
    for seg in (*raw_segments, *norm_segments):
        if seg in BLOCKED_K8S_RESOURCES or seg in BLOCKED_SUBRESOURCES:
            return f"blocked resource segment in --raw URL: {seg!r}"
    if RAW_WHOLE_CLUSTER_RE.match(normalized_path):
        query = parse_qs(parsed.query)
        limits = query.get(LIMIT_PARAM, [])
        if not limits or not any(val.isdigit() and int(val) > 0 for val in limits):
            return "whole-cluster --raw collection must include positive limit="
    return None


def _is_all_namespaces_flag(token: str) -> bool | None:
    if token == ALL_NS_SHORT or token == ALL_NS_LONG_FLAG:
        return True
    if token.startswith(ALL_NS_LONG_FLAG + FLAG_EQ):
        val = token.split(FLAG_EQ, 1)[1].strip().lower()
        return val not in ALL_NS_FALSY_VALUES
    return None


def _validate_kubectl_verbosity(value: str | None) -> str | None:
    if value is None or not value.isdigit() or int(value) > MAX_KUBECTL_VERBOSITY:
        return f"kubectl verbosity exceeds allowed maximum ({MAX_KUBECTL_VERBOSITY})"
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
    all_ns = False
    while idx < len(argv):
        token = argv[idx]
        if not token.startswith(FLAG_PREFIX) or token == FLAG_PREFIX:
            verb = token
            idx += 1
            break
        all_ns_flag = _is_all_namespaces_flag(token)
        if all_ns_flag is not None:
            all_ns = all_ns or all_ns_flag
            idx += 1
            continue
        following = argv[idx + 1] if idx + 1 < len(argv) else None
        name, value, consumed = _flag_name_and_value(token, following)
        if name in KUBECTL_FORBIDDEN_FLAGS:
            return f"forbidden kubectl flag: {name}"
        if name == CONTEXT_FLAG and (not value or not SAFE_CONTEXT_RE.match(value)):
            return "invalid kubectl --context value"
        if name in VERBOSITY_FLAGS:
            v_err = _validate_kubectl_verbosity(value)
            if v_err is not None:
                return v_err
        idx += SHORT_FLAG_LEN if consumed and name in KUBECTL_VALUE_FLAGS else 1
    if verb not in ALLOWED_KUBECTL_VERBS:
        return f"kubectl verb {verb!r} is not on the read-only allowlist"

    output_val: str | None = None
    raw_url: str | None = None
    positionals: list[str] = []
    while idx < len(argv):
        token = argv[idx]
        following = argv[idx + 1] if idx + 1 < len(argv) else None
        all_ns_flag = _is_all_namespaces_flag(token)
        if all_ns_flag is not None:
            all_ns = all_ns or all_ns_flag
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
            if name == CONTEXT_FLAG and (not value or not SAFE_CONTEXT_RE.match(value)):
                return "invalid kubectl --context value"
            if name in VERBOSITY_FLAGS:
                v_err = _validate_kubectl_verbosity(value)
                if v_err is not None:
                    return v_err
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
            json.dump(payload, handle, separators=(",", ":"), sort_keys=False)
            handle.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def prune_snapshot_dir(
    snapshot_dir: str | Path,
    *,
    max_files: int = DEFAULT_SNAPSHOT_DIR_MAX_FILES,
    max_bytes: int = DEFAULT_SNAPSHOT_DIR_MAX_BYTES,
    ttl_seconds: float = DEFAULT_SNAPSHOT_DIR_TTL_SECONDS,
    now: float | None = None,
) -> int:
    """Remove expired or excess snapshot JSON files from snapshot_dir, oldest first."""
    directory = Path(snapshot_dir)
    if not directory.is_dir():
        return 0
    current = time.time() if now is None else float(now)
    entries: list[tuple[float, int, Path]] = []
    removed = 0
    try:
        for child in directory.iterdir():
            if child.is_symlink():
                continue
            if child.name.endswith(ATOMIC_TMP_SUFFIX):
                try:
                    st = child.stat()
                    if (current - float(st.st_mtime)) > DEFAULT_SNAPSHOT_TMP_TTL_SECONDS:
                        child.unlink()
                        removed += 1
                except OSError:
                    pass
                continue
            if not child.name.endswith(JSON_FILE_SUFFIX):
                continue
            try:
                st = child.stat()
            except OSError:
                continue
            entries.append((float(st.st_mtime), int(st.st_size), child))
    except OSError:
        return 0

    kept: list[tuple[float, int, Path]] = []
    for mtime, size, path in entries:
        if ttl_seconds > 0 and (current - mtime) > ttl_seconds:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        else:
            kept.append((mtime, size, path))

    kept.sort(key=lambda item: item[0])
    total_bytes = sum(item[1] for item in kept)
    idx = 0
    while idx < len(kept) and (
        (max_files > 0 and (len(kept) - idx) > max_files)
        or (max_bytes > 0 and total_bytes > max_bytes)
    ):
        _, size, path = kept[idx]
        idx += 1
        try:
            path.unlink()
            removed += 1
            total_bytes -= size
        except OSError:
            total_bytes -= size
    return removed


def _maybe_prune_snapshot_dir(directory: Path) -> None:
    key = str(directory.resolve())
    mono = time.monotonic()
    with _SNAPSHOT_PRUNE_LOCK:
        last = _SNAPSHOT_LAST_PRUNE.get(key)
        if last is not None and (mono - last) < DEFAULT_SNAPSHOT_PRUNE_INTERVAL_SECONDS:
            return
        if len(_SNAPSHOT_LAST_PRUNE) >= 512:
            _SNAPSHOT_LAST_PRUNE.clear()
        _SNAPSHOT_LAST_PRUNE[key] = mono
    try:
        prune_snapshot_dir(directory)
    except OSError:
        pass


def _execute_snapshot_item(
    entry: dict[str, Any],
    item_name: str,
    rendered: list[str],
    item_timeout: float,
    item_max_bytes: int,
    overall_deadline: float | None,
    total_timeout_seconds: float,
    runner: CommandRunner | None,
) -> dict[str, Any]:
    effective_timeout = item_timeout
    if overall_deadline is not None:
        remaining = overall_deadline - time.monotonic()
        if remaining <= 0:
            return {
                "name": item_name,
                "command": rendered,
                "status": SNAPSHOT_STATUS_TIMEOUT,
                "exit_code": EXIT_CODE_UNRUN,
                "duration_ms": 0,
                "stdout_sha256": sha256_hex(b""),
                "truncated": False,
                "content": "",
                "error": f"snapshot total timeout ({total_timeout_seconds}s) exceeded",
            }
        effective_timeout = max(0.05, min(item_timeout, remaining))

    started = time.monotonic()
    try:
        if runner is not None:
            result = runner(rendered, effective_timeout)
        else:
            result = _streaming_runner(rendered, effective_timeout, item_max_bytes)
    except FileNotFoundError:
        duration_ms = int((time.monotonic() - started) * MS_PER_SECOND)
        return {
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
    except (OSError, RuntimeError) as exc:
        duration_ms = int((time.monotonic() - started) * MS_PER_SECOND)
        return {
            "name": item_name,
            "command": rendered,
            "status": SNAPSHOT_STATUS_ERROR,
            "exit_code": EXIT_CODE_UNRUN,
            "duration_ms": duration_ms,
            "stdout_sha256": sha256_hex(b""),
            "truncated": False,
            "content": "",
            "error": str(exc),
        }
    duration_ms = int((time.monotonic() - started) * MS_PER_SECOND)
    raw_stdout = result.stdout or b""
    digest = sha256_hex(raw_stdout)
    truncated = len(raw_stdout) > item_max_bytes or bool(result.truncated_early)
    kept_bytes = raw_stdout[:item_max_bytes] if len(raw_stdout) > item_max_bytes else raw_stdout
    text_out = kept_bytes.decode("utf-8", errors="replace")
    stderr_text = (result.stderr or b"")[:item_max_bytes].decode(
        "utf-8", errors="replace"
    ).strip()
    if result.timed_out:
        status = SNAPSHOT_STATUS_TIMEOUT
        error_msg = stderr_text or f"command timed out after {effective_timeout}s"
        content: Any = text_out
    elif result.truncated_early or (truncated and result.exit_code == 0):
        status = SNAPSHOT_STATUS_TRUNCATED
        error_msg = f"stdout truncated at {item_max_bytes} bytes"
        content = text_out
    elif result.exit_code != 0:
        status = SNAPSHOT_STATUS_ERROR
        error_msg = stderr_text or f"command exited with status {result.exit_code}"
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
    return {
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


def capture_snapshot(
    spec_name_or_path: str,
    target: dict[str, Any],
    *,
    signal_id: str = "",
    context: str = "",
    timeout_seconds: float | None = None,
    total_timeout_seconds: float = DEFAULT_TOTAL_TIMEOUT_SECONDS,
    max_output_bytes: int | None = None,
    max_concurrent_snapshots: int | None = None,
    semaphore: threading.Semaphore | None = None,
    spec: dict[str, Any] | None = None,
    output_path: str | Path | None = None,
    snapshot_dir: str | Path | None = None,
    extra_dirs: list[Path] | tuple[Path, ...] | None = None,
    runner: CommandRunner | None = None,
    command_runner: CommandRunner | None = None,
    captured_at: str | None = None,
    allow_path: bool = False,
) -> dict[str, Any]:
    """Execute a declarative read-only snapshot spec and return kube-agents.snapshot/v1."""
    if not isinstance(target, dict):
        raise SnapshotError("target must be a JSON object")
    if runner is not None and command_runner is not None:
        raise SnapshotError("pass only one of runner or command_runner")
    active_runner = command_runner if command_runner is not None else runner
    loaded_spec = (
        spec
        if spec is not None
        else load_snapshot_spec(
            spec_name_or_path, extra_dirs=extra_dirs, allow_path=allow_path
        )
    )
    spec_name = str(loaded_spec.get("name", spec_name_or_path))
    clean_target = normalize_snapshot_target(target)
    stamp = captured_at or utc_now_iso()
    snapshot_id = compute_snapshot_id(spec_name, signal_id, stamp, clean_target)

    sem = semaphore if semaphore is not None else _get_snapshot_semaphore(max_concurrent_snapshots)
    if not sem.acquire(blocking=False):
        return {
            "schema": SNAPSHOT_SCHEMA,
            "snapshot_id": snapshot_id,
            "spec_name": spec_name,
            "captured_at": stamp,
            "signal_id": signal_id,
            "target": clean_target,
            "status": SNAPSHOT_STATUS_SKIPPED,
            "reason": "snapshot concurrency limit reached",
            "items": [_skipped_item("snapshot", "snapshot concurrency limit reached")],
        }

    try:
        base_timeout = float(
            loaded_spec.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
            if timeout_seconds is None
            else timeout_seconds
        )
        base_timeout = max(0.1, min(base_timeout, MAX_TIMEOUT_SECONDS))
        base_max_bytes = int(
            loaded_spec.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
            if max_output_bytes is None
            else max_output_bytes
        )
        base_max_bytes = max(1, min(base_max_bytes, MAX_OUTPUT_BYTES_CEILING))
        overall_deadline = (
            time.monotonic() + float(total_timeout_seconds)
            if total_timeout_seconds and float(total_timeout_seconds) > 0
            else None
        )

        commands = [
            entry for entry in loaded_spec.get("commands", [])[:DEFAULT_MAX_COMMANDS]
            if isinstance(entry, dict)
        ]
        ordered_items: list[dict[str, Any] | None] = [None] * len(commands)
        runnable: list[tuple[int, dict[str, Any], str, list[str], float, int]] = []
        clean_context = context.strip()

        for idx, entry in enumerate(commands):
            item_name = str(entry.get("name", "unnamed"))
            required = entry.get("require") or []
            missing = [field for field in required if not clean_target.get(str(field))]
            if missing:
                ordered_items[idx] = _skipped_item(
                    item_name,
                    f"missing required target field(s): {', '.join(str(m) for m in missing)}",
                )
                continue
            require_absent = entry.get("require_absent") or []
            present = [field for field in require_absent if clean_target.get(str(field))]
            if present:
                ordered_items[idx] = _skipped_item(
                    item_name,
                    f"skipped because target field(s) present: {', '.join(str(p) for p in present)}",
                )
                continue
            template_argv = entry.get("argv")
            if not isinstance(template_argv, list) or not template_argv:
                ordered_items[idx] = _skipped_item(item_name, "command entry has empty argv")
                continue
            rendered, render_err = _render_argv(template_argv, clean_target, clean_context)
            if render_err or rendered is None:
                ordered_items[idx] = _skipped_item(item_name, render_err)
                continue
            refusal = validate_command(rendered)
            if refusal is not None:
                ordered_items[idx] = {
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
                continue
            item_timeout = min(
                float(entry.get("timeout_seconds", base_timeout)), MAX_TIMEOUT_SECONDS
            )
            item_max_bytes = min(
                int(entry.get("max_output_bytes", base_max_bytes)), MAX_OUTPUT_BYTES_CEILING
            )
            runnable.append((idx, entry, item_name, rendered, item_timeout, item_max_bytes))

        if len(runnable) == 1:
            idx, entry, item_name, rendered, item_timeout, item_max_bytes = runnable[0]
            ordered_items[idx] = _execute_snapshot_item(
                entry,
                item_name,
                rendered,
                item_timeout,
                item_max_bytes,
                overall_deadline,
                total_timeout_seconds,
                active_runner,
            )
        elif len(runnable) > 1:
            workers = min(DEFAULT_SNAPSHOT_COMMAND_WORKERS, len(runnable))
            executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="snap-cmd")
            timed_out_any = False
            try:
                future_map = {}
                for task in runnable:
                    idx, entry, item_name, rendered, item_timeout, item_max_bytes = task
                    fut = executor.submit(
                        _execute_snapshot_item,
                        entry,
                        item_name,
                        rendered,
                        item_timeout,
                        item_max_bytes,
                        overall_deadline,
                        total_timeout_seconds,
                        active_runner,
                    )
                    future_map[fut] = (idx, item_name, rendered)
                wait_timeout = (
                    max(0.0, overall_deadline - time.monotonic())
                    if overall_deadline is not None
                    else None
                )
                done, not_done = futures_wait(future_map.keys(), timeout=wait_timeout)
                for fut in done:
                    idx, item_name, rendered = future_map[fut]
                    try:
                        ordered_items[idx] = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        ordered_items[idx] = {
                            "name": item_name,
                            "command": rendered,
                            "status": SNAPSHOT_STATUS_ERROR,
                            "exit_code": EXIT_CODE_UNRUN,
                            "duration_ms": 0,
                            "stdout_sha256": sha256_hex(b""),
                            "truncated": False,
                            "content": "",
                            "error": str(exc),
                        }
                if not_done:
                    timed_out_any = True
                    for fut in not_done:
                        fut.cancel()
                        idx, item_name, rendered = future_map[fut]
                        ordered_items[idx] = {
                            "name": item_name,
                            "command": rendered,
                            "status": SNAPSHOT_STATUS_TIMEOUT,
                            "exit_code": EXIT_CODE_UNRUN,
                            "duration_ms": int(max(0.0, float(total_timeout_seconds)) * MS_PER_SECOND),
                            "stdout_sha256": sha256_hex(b""),
                            "truncated": False,
                            "content": "",
                            "error": f"snapshot total timeout ({total_timeout_seconds}s) exceeded",
                        }
            finally:
                executor.shutdown(wait=not timed_out_any, cancel_futures=True)

        items = [item for item in ordered_items if item is not None]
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
            snap_dir = Path(snapshot_dir)
            dest = snap_dir / f"{snapshot_id}{JSON_FILE_SUFFIX}"
            _atomic_write_json(dest, snapshot)
            _maybe_prune_snapshot_dir(snap_dir)
        return snapshot
    finally:
        sem.release()
