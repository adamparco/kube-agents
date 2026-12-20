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
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import autonomy

SUPPORTED_FORGES = ("github", "gitlab", "gitea", "bitbucket", "bitbucket-datacenter")
DEFAULT_FORGE = "github"
FORGE_AUTH_TOKEN_ENV = "FORGE_AUTH_TOKEN"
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
            raise KillSwitchError(f"{method} {rel} returned HTTP {exc.code}: {detail}") from None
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


def run_killswitch(
    *,
    repo: str,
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
) -> dict[str, Any]:
    """Execute or simulate (dry-run) the emergency auto-merge kill switch."""
    _, vcs_broker = _import_forge_modules()

    name = str(getattr(forge_adapter, "name", "") or forge_name).strip().lower()
    slug = resolve_repo_slug(repo)
    resolved_reason = str(reason or DEFAULT_REASON).strip() or DEFAULT_REASON
    adapter = forge_adapter or build_forge_adapter(name)
    if api is None:
        base = api_base.strip() or DEFAULT_API_BASES.get(name, "")
        token_value = os.environ.get(token_env, "").strip() if token_env else ""
        api = make_http_api(base, forge_name=name, token=token_value)

    autonomy_before = autonomy.get_status(scope=scope, state_file=state_file)
    if execute:
        autonomy_after = autonomy.pause(actor=actor, reason=resolved_reason, scope=scope, state_file=state_file)
    else:
        autonomy_after = {
            **autonomy_before,
            "would_pause": True,
            "effective_level": autonomy.LEVEL_EXPLAIN,
        }

    cleared = vcs_broker.clear_automerge_marks_for_forge(
        adapter,
        api,
        slug,
        numbers=numbers,
        reason=resolved_reason,
        execute=execute,
    )
    return {
        "dry_run": not execute,
        "executed": execute,
        "forge": name,
        "repo": slug,
        "actor": actor,
        "reason": resolved_reason,
        "autonomy": {
            "paused": autonomy_after["paused"],
            "would_pause": not execute,
            "effective_level": autonomy_after["effective_level"],
            "scope": autonomy_after["scope"],
            "state_file": autonomy_after["state_file"],
        },
        **cleared,
    }
