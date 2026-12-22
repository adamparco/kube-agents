"""Emergency kill switch across all 5 kube-agents forge adapters.

Default mode is dry-run (`execute=False`). With `execute=True`, it pauses
autonomy via `autonomy.pause` and calls `vcs_broker.clear_automerge_marks_for_forge`
to strip `kube-agents:auto-merge` labels and reset `kube-agents/auto-merge`
commit statuses (using a non-blocking `canceled` state on GitLab so human
merges are not blocked when "Pipelines must succeed" is enabled).
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from . import autonomy

SUPPORTED_FORGES = ("github", "gitlab", "gitea", "bitbucket", "bitbucket-datacenter")
DEFAULT_FORGE = "github"
FORGE_AUTH_TOKEN_ENV = "FORGE_AUTH_TOKEN"
CREDENTIAL_PROXY_URL_ENV = "CREDENTIAL_PROXY_URL"
DEFAULT_MAX_WORKERS = 4
DEFAULT_MAX_MUTATIONS_PER_MINUTE = 60
HTTP_TIMEOUT_SECONDS = 20
GIT_REMOTE_TIMEOUT_SECONDS = 10
DEFAULT_HOSTS = {
    "github": "github.com",
    "gitlab": "gitlab.com",
    "gitea": "gitea.example.test",
    "bitbucket": "bitbucket.org",
    "bitbucket-datacenter": "bitbucket.example.test",
}
DEFAULT_API_BASES = {
    "github": "https://api.github.com",
    "gitlab": "https://gitlab.com/api/v4",
    "gitea": "https://gitea.example.test/api/v1",
    "bitbucket": "https://api.bitbucket.org/2.0",
    "bitbucket-datacenter": "https://bitbucket.example.test/rest/api/1.0",
}
TOKEN_HEADERS = {
    "github": ("Authorization", "Bearer "),
    "gitlab": ("PRIVATE-TOKEN", ""),
    "gitea": ("Authorization", "token "),
    "bitbucket": ("Authorization", "Bearer "),
    "bitbucket-datacenter": ("Authorization", "Bearer "),
}
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
PLACEHOLDER_TOKEN_PATH = "/dev/null"
DEFAULT_REASON = "emergency killswitch"


class KillSwitchError(RuntimeError):
    """Raised when the kill switch cannot resolve its forge or repository."""

    def __init__(self, message: str, *, status: int | None = None, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def _import_sibling(module_name: str) -> Any:
    """Import a sibling module under `agents/platform/scripts`."""
    scripts_dir = str(Path(__file__).resolve().parents[2])
    inserted = False
    if scripts_dir not in sys.path or sys.path[0] != scripts_dir:
        sys.path.insert(0, scripts_dir)
        inserted = True
    try:
        return importlib.import_module(module_name)
    finally:
        if inserted and sys.path and sys.path[0] == scripts_dir:
            sys.path.pop(0)


def _import_forge_modules() -> tuple[Any, Any]:
    """Import sibling `providers` and `vcs_broker`, avoiding foreign `providers` shadowing (e.g. Hermes)."""
    scripts_dir = str(Path(__file__).resolve().parents[2])
    inserted = False
    if scripts_dir not in sys.path or sys.path[0] != scripts_dir:
        sys.path.insert(0, scripts_dir)
        inserted = True
    stashed: dict[str, Any] = {}
    existing = sys.modules.get("providers")
    if existing is not None and not hasattr(existing, "AVAILABLE"):
        for key in list(sys.modules):
            if key == "providers" or key.startswith("providers."):
                stashed[key] = sys.modules.pop(key)
    try:
        providers_mod = importlib.import_module("providers")
        if not hasattr(providers_mod, "AVAILABLE"):
            raise KillSwitchError(f"shadowed providers module lacks AVAILABLE: {getattr(providers_mod, '__file__', '')}")
        vcs_broker_mod = importlib.import_module("vcs_broker")
        return providers_mod, vcs_broker_mod
    finally:
        if stashed:
            for key in list(sys.modules):
                if key == "providers" or key.startswith("providers."):
                    sys.modules.pop(key, None)
            sys.modules.update(stashed)
        if inserted and sys.path and sys.path[0] == scripts_dir:
            sys.path.pop(0)


def build_forge_adapter(forge_name: str, *, host: str = "") -> Any:
    """Instantiate one of the 5 `providers` forge adapters by name."""
    name = str(forge_name or "").strip().lower()
    if name not in SUPPORTED_FORGES:
        raise KillSwitchError(f"unsupported forge {forge_name!r}; expected one of {', '.join(SUPPORTED_FORGES)}")
    providers_mod, _ = _import_forge_modules()
    available = providers_mod.AVAILABLE

    cls = next((item for item in available if item.name == name), None)
    if cls is None:
        raise KillSwitchError(f"provider adapter {name!r} is not registered")
    resolved_host = (host or DEFAULT_HOSTS[name]).strip().lower()
    if name == "github" and resolved_host == DEFAULT_HOSTS["github"]:
        instances = list(cls.for_config({}))
        if instances:
            return instances[0]
    cfg = {
        "forges": [
            {
                "provider": name,
                "host": resolved_host,
                "token_path": PLACEHOLDER_TOKEN_PATH,
                "allowed_paths": [],
            }
        ]
    }
    instances = list(cls.for_config(cfg))
    if not instances:
        raise KillSwitchError(f"could not construct adapter for {name!r}")
    return instances[0]


def make_http_api(
    base_url: str,
    *,
    forge_name: str,
    token: str = "",
    timeout: int = HTTP_TIMEOUT_SECONDS,
) -> Callable[..., Any]:
    """Build a minimal stdlib HTTP callback matching `providers` `api(method, path, ...)`."""
    parsed_base = urllib.parse.urlparse(base_url.rstrip("/"))
    if parsed_base.scheme not in ("http", "https") or not parsed_base.netloc:
        raise KillSwitchError(f"invalid api base URL: {base_url!r}")
    header_name, header_prefix = TOKEN_HEADERS.get(forge_name, ("Authorization", "Bearer "))
    is_loopback = (parsed_base.hostname or "").lower() in LOOPBACK_HOSTS
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if is_loopback else urllib.request.build_opener()
    root = base_url.rstrip("/")

    def api(
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
        **extra: Any,
    ) -> Any:
        del extra
        rel = path.lstrip("/")
        url = f"{root}/{rel}"
        if params:
            query = urllib.parse.urlencode([(k, v) for k, v in params.items() if v is not None], doseq=True)
            if query:
                url = f"{url}?{query}"
        req_headers = {"Accept": "application/json"}
        if token:
            req_headers[header_name] = f"{header_prefix}{token}"
        if headers:
            req_headers.update(headers)
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read()
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            retry_after: float | None = None
            raw_ra = exc.headers.get("Retry-After") if exc.headers else None
            if raw_ra:
                try:
                    retry_after = float(str(raw_ra).strip())
                except ValueError:
                    retry_after = None
            raise KillSwitchError(
                f"{method} {rel} returned HTTP {exc.code}: {detail}",
                status=int(exc.code),
                retry_after=retry_after,
            ) from None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise KillSwitchError(f"{method} {rel} failed: {exc}") from None

    return api


def resolve_repo_slug(repo: str) -> str:
    """Resolve a local git directory or remote URL or `owner/repo` slug to `owner/repo`."""
    cleaned = str(repo or "").strip()
    if not cleaned:
        raise KillSwitchError("repo must be non-empty")
    candidate = Path(cleaned)
    if candidate.is_dir():
        proc = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "config", "--get", "remote.origin.url"],
            cwd=str(candidate),
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_REMOTE_TIMEOUT_SECONDS,
        )
        remote = proc.stdout.strip()
        if proc.returncode != 0 or not remote:
            raise KillSwitchError(f"could not read remote.origin.url from {candidate}")
        cleaned = remote
    if ":" in cleaned and "@" not in cleaned.split(":", 1)[0]:
        prefix, _, rest = cleaned.partition(":")
        if prefix.strip().lower() in SUPPORTED_FORGES and "/" in rest:
            cleaned = rest.strip()
    if cleaned.startswith(("http://", "https://", "ssh://")):
        parsed = urllib.parse.urlparse(cleaned)
        slug = parsed.path.strip("/")
    elif ":" in cleaned and "@" in cleaned.split(":", 1)[0]:
        slug = cleaned.split(":", 1)[1].strip("/")
    else:
        slug = cleaned.strip("/")
    if slug.endswith(".git"):
        slug = slug[: -len(".git")]
    if not slug or "/" not in slug:
        raise KillSwitchError(f"could not determine owner/repo slug from {repo!r}")
    return slug


class _MutationPacer:
    """Simple thread-safe token interval limiter for forge write mutations."""

    def __init__(self, max_per_minute: int, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self._interval = (60.0 / float(max_per_minute)) if max_per_minute > 0 else 0.0
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self) -> None:
        if self._interval <= 0.0:
            return
        with self._lock:
            now = time.monotonic()
            delay = self._next_at - now
            if delay > 0.0:
                self._next_at += self._interval
            else:
                self._next_at = now + self._interval
                delay = 0.0
        if delay > 0.0:
            self._sleep(delay)


def _collect_repos(
    *,
    repo: str | None,
    repos: Sequence[str] | None,
    repos_file: str | Path | None,
    all_managed_repos: bool,
) -> list[str]:
    collected: list[str] = []
    if repo and str(repo).strip():
        collected.append(str(repo).strip())
    if repos:
        for item in repos:
            for part in str(item).split(","):
                cleaned = part.strip()
                if cleaned:
                    collected.append(cleaned)
    if repos_file:
        path = Path(repos_file)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise KillSwitchError(f"could not read repos file {repos_file}: {exc}") from exc
        for line in text.splitlines():
            stripped = line.split("#", 1)[0].strip()
            if not stripped:
                continue
            for part in stripped.split(","):
                cleaned = part.strip()
                if cleaned:
                    collected.append(cleaned)
    if all_managed_repos:
        try:
            gitops_workspace = _import_sibling("gitops_workspace")
            managed = gitops_workspace.get_managed_repos() or []
        except Exception as exc:  # noqa: BLE001
            raise KillSwitchError(f"could not read managed repositories: {exc}") from exc
        for item in managed:
            cleaned = str(item or "").strip()
            if cleaned:
                collected.append(cleaned)
    unique = list(dict.fromkeys(collected))
    if not unique:
        raise KillSwitchError("at least one repository must be specified (--repo, --repos, --repos-file, or --all-managed-repos)")
    return unique


def _load_cursor(path: Path) -> set[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if isinstance(data, dict) and isinstance(data.get("completed"), list):
        return {str(item) for item in data["completed"] if isinstance(item, str) and item}
    return set()


def _save_cursor(path: Path, completed: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".killswitch-cursor-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"completed": sorted(completed)}, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _clear_via_broker(
    vcs_broker: Any,
    raw_repo: str,
    *,
    numbers: Sequence[int] | None,
    reason: str,
    execute: bool,
) -> dict[str, Any]:
    vcs_client = _import_sibling("vcs_client")
    payload: dict[str, Any] = {
        "repository": raw_repo,
        "reason": reason,
        "execute": execute,
    }
    if numbers is not None:
        payload["numbers"] = list(numbers)
    try:
        return dict(vcs_client.call(vcs_broker.CLEAR_AUTOMERGE_MARKS_VERB, payload))
    except Exception as exc:  # noqa: BLE001
        raise KillSwitchError(f"broker clear-automerge-marks failed for {raw_repo}: {exc}") from exc


def run_killswitch(
    *,
    repo: str | None = None,
    repos: Sequence[str] | None = None,
    repos_file: str | Path | None = None,
    all_managed_repos: bool = False,
    forge_name: str = DEFAULT_FORGE,
    actor: str = "operator",
    reason: str = DEFAULT_REASON,
    execute: bool = False,
    scope: str | None = None,
    state_file: str | Path | None = None,
    api_base: str = "",
    token_env: str = FORGE_AUTH_TOKEN_ENV,
    forge_adapter: Any = None,
    api: Callable[..., Any] | None = None,
    numbers: Sequence[int] | None = None,
    max_workers: int = DEFAULT_MAX_WORKERS,
    state_cursor: str | Path | None = None,
    max_mutations_per_minute: int = DEFAULT_MAX_MUTATIONS_PER_MINUTE,
    via_broker: bool | None = None,
) -> dict[str, Any]:
    """Execute or simulate (dry-run) the emergency auto-merge kill switch."""
    _, vcs_broker = _import_forge_modules()

    raw_repos = _collect_repos(
        repo=repo,
        repos=repos,
        repos_file=repos_file,
        all_managed_repos=all_managed_repos,
    )
    multi_mode = (
        len(raw_repos) > 1
        or repos is not None
        or repos_file is not None
        or all_managed_repos
        or state_cursor is not None
    )
    use_broker = (
        bool(via_broker)
        if via_broker is not None
        else (
            bool(os.environ.get(CREDENTIAL_PROXY_URL_ENV, "").strip())
            and forge_adapter is None
            and api is None
            and not str(api_base or "").strip()
        )
    )
    name = str(getattr(forge_adapter, "name", "") or forge_name).strip().lower()
    resolved_reason = str(reason or DEFAULT_REASON).strip() or DEFAULT_REASON

    adapter = None
    http_api = api
    if not use_broker:
        adapter = forge_adapter or build_forge_adapter(name)
        if http_api is None:
            base = api_base.strip() or DEFAULT_API_BASES.get(name, "")
            token_value = os.environ.get(token_env, "").strip() if token_env else ""
            http_api = make_http_api(base, forge_name=name, token=token_value)

    autonomy_before = autonomy.get_status(scope=scope, state_file=state_file)
    if execute:
        autonomy_after = autonomy.pause(
            actor=actor,
            reason=resolved_reason,
            scope=scope,
            state_file=state_file,
            notify_broker=True,
        )
    else:
        autonomy_after = {
            **autonomy_before,
            "would_pause": True,
            "effective_level": autonomy.LEVEL_EXPLAIN,
        }

    autonomy_summary = {
        "paused": autonomy_after["paused"],
        "would_pause": not execute,
        "effective_level": autonomy_after["effective_level"],
        "scope": autonomy_after["scope"],
        "state_file": autonomy_after["state_file"],
    }
    pacer = _MutationPacer(max_mutations_per_minute if execute else 0)

    def _run_one(raw_target: str) -> tuple[str, dict[str, Any]]:
        if use_broker:
            try:
                slug = resolve_repo_slug(raw_target)
            except KillSwitchError:
                slug = raw_target
            cleared = _clear_via_broker(
                vcs_broker,
                raw_target,
                numbers=numbers,
                reason=resolved_reason,
                execute=execute,
            )
            return slug, cleared
        slug = resolve_repo_slug(raw_target)
        cleared = vcs_broker.clear_automerge_marks_for_forge(
            adapter,
            http_api,
            slug,
            numbers=numbers,
            reason=resolved_reason,
            execute=execute,
            before_mutation=pacer.wait if execute and max_mutations_per_minute > 0 else None,
        )
        return slug, cleared

    if not multi_mode:
        slug, cleared = _run_one(raw_repos[0])
        return {
            "dry_run": not execute,
            "executed": execute,
            "forge": name,
            "repo": slug,
            "actor": actor,
            "reason": resolved_reason,
            "via_broker": use_broker,
            "autonomy": autonomy_summary,
            **cleared,
        }

    cursor_path = Path(state_cursor) if state_cursor else None
    completed = _load_cursor(cursor_path) if cursor_path else set()
    cursor_lock = threading.Lock()
    results: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []
    todo: list[str] = []
    for raw_target in raw_repos:
        if raw_target in completed:
            skipped.append(raw_target)
            continue
        todo.append(raw_target)

    def _worker(raw_target: str) -> tuple[str, dict[str, Any]]:
        try:
            slug, cleared = _run_one(raw_target)
        except Exception as exc:  # noqa: BLE001 -- continue remaining repos
            return raw_target, {
                "proposals_scanned": 0,
                "labels_removed": [],
                "statuses_reset": [],
                "errors": [str(exc)],
            }
        entry = {"repo": slug, **cleared}
        if execute and cursor_path is not None and not cleared.get("errors"):
            with cursor_lock:
                completed.add(raw_target)
                _save_cursor(cursor_path, completed)
        return raw_target, entry

    worker_count = max(1, min(int(max_workers or 1), max(1, len(todo))))
    if todo:
        if worker_count == 1:
            for raw_target in todo:
                key, entry = _worker(raw_target)
                results[key] = entry
        else:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                future_map = {pool.submit(_worker, raw_target): raw_target for raw_target in todo}
                for fut in as_completed(future_map):
                    key, entry = fut.result()
                    results[key] = entry

    ordered_results = {raw_target: results[raw_target] for raw_target in todo if raw_target in results}
    total_scanned = sum(int(item.get("proposals_scanned") or 0) for item in ordered_results.values())
    all_labels = [
        {"repo": key, **lbl}
        for key, item in ordered_results.items()
        for lbl in (item.get("labels_removed") or [])
        if isinstance(lbl, dict)
    ]
    all_statuses = [
        {"repo": key, **st}
        for key, item in ordered_results.items()
        for st in (item.get("statuses_reset") or [])
        if isinstance(st, dict)
    ]
    all_errors = [
        f"{key}: {err}"
        for key, item in ordered_results.items()
        for err in (item.get("errors") or [])
    ]
    return {
        "dry_run": not execute,
        "executed": execute,
        "forge": name,
        "via_broker": use_broker,
        "actor": actor,
        "reason": resolved_reason,
        "autonomy": autonomy_summary,
        "repos_total": len(raw_repos),
        "repos_processed": len(ordered_results),
        "repos_skipped": len(skipped),
        "proposals_scanned": total_scanned,
        "labels_removed": all_labels,
        "statuses_reset": all_statuses,
        "errors": all_errors,
        "results": ordered_results,
    }
