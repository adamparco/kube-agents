"""Cross-platform autonomy state controller bridging `dial_state.py`.

Supports Slack member IDs (`U...`/`W...`), email addresses, and generic actor
IDs, scoped overrides (for example `dev`, `prod`, or `global`), atomic JSON
persistence compatible with `dial_state.py`, and an append-only bounded audit
log.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover -- non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

LEVEL_EXPLAIN = "explain"
LEVEL_PROPOSE = "propose"
LEVEL_AUTOMERGE = "automerge"
VALID_LEVELS = (LEVEL_EXPLAIN, LEVEL_PROPOSE, LEVEL_AUTOMERGE)
DEFAULT_LEVEL = LEVEL_PROPOSE

SCOPE_GLOBAL = "global"
ACTION_STATUS = "status"
ACTION_PAUSE = "pause"
ACTION_RESUME = "resume"
ACTION_SET = "set"

ADMINS_ENV = "KUBEAGENTS_AUTONOMY_ADMINS"
DEFAULT_STATE_RELATIVE = "kube-agents/dial.json"
DEFAULT_DATA_DIR = "/opt/data"
MAX_AUDIT_ENTRIES = 1000
MAX_REASON_CHARS = 500
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
TEMP_FILE_PREFIX = ".autonomy-"

SLACK_ID_RE = re.compile(r"^[UW][A-Z0-9]{2,20}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
GENERIC_ACTOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+/=-]{0,253}$")
_SCOPE_SEGMENT = r"[a-z0-9](?:[-_.a-z0-9]{0,61}[a-z0-9])?"
SCOPE_RE = re.compile(rf"^{_SCOPE_SEGMENT}(?:/{_SCOPE_SEGMENT})?$")

_WRITE_LOCK = threading.Lock()


class AutonomyError(ValueError):
    """Raised when an autonomy state read, write, or authorization check fails."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(TIMESTAMP_FORMAT)


def default_state_path() -> Path:
    """Return the shared `dial_state.py` JSON path without importing heavy runtime deps."""
    try:
        import dial_state

        return dial_state.state_path()
    except Exception:  # noqa: BLE001 -- fallback when run outside the agent image
        return Path(os.environ.get("HERMES_HOME") or DEFAULT_DATA_DIR) / DEFAULT_STATE_RELATIVE


def resolve_state_path(state_file: str | Path | None = None) -> Path:
    if state_file:
        return Path(state_file)
    return default_state_path()


def classify_actor(actor: str) -> str:
    """Return `'slack'`, `'email'`, or `'generic'` for a valid actor id, or raise."""
    cleaned = str(actor or "").strip()
    if not cleaned:
        raise AutonomyError("actor must be non-empty")
    if SLACK_ID_RE.fullmatch(cleaned):
        return "slack"
    if EMAIL_RE.fullmatch(cleaned):
        return "email"
    if GENERIC_ACTOR_RE.fullmatch(cleaned):
        return "generic"
    raise AutonomyError(f"invalid actor identifier: {cleaned!r}")


def normalize_scope(scope: str | None) -> str:
    cleaned = str(scope or "").strip().lower()
    if not cleaned or cleaned == SCOPE_GLOBAL:
        return SCOPE_GLOBAL
    if ".." in cleaned or not SCOPE_RE.fullmatch(cleaned):
        raise AutonomyError(f"invalid scope {scope!r}")
    return cleaned


def _configured_admins() -> set[str]:
    raw = os.environ.get(ADMINS_ENV, "").strip()
    if not raw or raw.lower() == "none":
        return set()
    entries = {part.strip().casefold() for part in raw.split(",") if part.strip()}
    return entries


def _check_admin(actor: str) -> None:
    allowed = _configured_admins()
    if not allowed:
        raise AutonomyError(
            f"{ADMINS_ENV} is unset or set to 'none' (fail-closed); "
            f"set {ADMINS_ENV} to a comma-separated list of authorized actor IDs "
            "(for example 'oncall@example.com,U01234567') to change autonomy state"
        )
    if actor.strip().casefold() not in allowed:
        raise AutonomyError(f"actor {actor!r} is not listed in {ADMINS_ENV}")


@contextmanager
def _state_lock(path: Path) -> Iterator[None]:
    """Serialize state mutations across threads and local processes."""
    with _WRITE_LOCK:
        if fcntl is None:
            yield
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.parent / f".{path.name}.lock"
        with lock_path.open("a+b") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _read_raw(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise AutonomyError(f"could not read autonomy state {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise AutonomyError(f"autonomy state {path} is not a JSON object")
    return data


def _write_atomic(path: Path, state: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=TEMP_FILE_PREFIX)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _append_audit(
    state: dict[str, Any],
    *,
    action: str,
    scope: str,
    actor: str,
    actor_kind: str,
    reason: str,
    before_level: str,
    after_level: str,
    now_iso: str,
) -> None:
    log = state.get("audit_log")
    entries = list(log) if isinstance(log, list) else []
    entries.append({
        "timestamp": now_iso,
        "action": action,
        "scope": scope,
        "actor": actor,
        "actor_kind": actor_kind,
        "reason": str(reason or "").strip()[:MAX_REASON_CHARS],
        "before_level": before_level,
        "after_level": after_level,
    })
    if len(entries) > MAX_AUDIT_ENTRIES:
        entries = entries[-MAX_AUDIT_ENTRIES:]
    state["audit_log"] = entries


def _report_to_broker(level: str) -> bool:
    try:
        import dial_state

        return bool(dial_state.report_level(level))
    except Exception:  # noqa: BLE001 -- local CLI runs without a broker
        return False


def _view(raw: Mapping[str, Any], scope: str, path: Path) -> dict[str, Any]:
    global_level = raw.get("level") if raw.get("level") in VALID_LEVELS else DEFAULT_LEVEL
    global_paused = bool(raw.get("paused", False))
    scopes = raw.get("scopes") if isinstance(raw.get("scopes"), Mapping) else {}
    scope_entry = scopes.get(scope) if scope != SCOPE_GLOBAL and isinstance(scopes.get(scope), Mapping) else None
    if scope_entry is not None:
        effective = scope_entry.get("level") if scope_entry.get("level") in VALID_LEVELS else global_level
        paused = bool(scope_entry.get("paused", False)) or global_paused
        if global_paused:
            effective = LEVEL_EXPLAIN
    else:
        effective = LEVEL_EXPLAIN if global_paused else global_level
        paused = global_paused
    audit_log = raw.get("audit_log") if isinstance(raw.get("audit_log"), list) else []
    return {
        "state_file": str(path),
        "scope": scope,
        "level": global_level,
        "effective_level": effective,
        "paused": paused,
        "global_paused": global_paused,
        "previous_level": raw.get("previous_level") or "",
        "set_by": str(raw.get("set_by") or ""),
        "set_at": int(raw.get("set_at") or 0),
        "paused_by": str(raw.get("paused_by") or ""),
        "paused_at": str(raw.get("paused_at") or ""),
        "pause_reason": str(raw.get("pause_reason") or ""),
        "scopes": dict(scopes),
        "audit_log": list(audit_log),
    }


def get_status(*, scope: str | None = None, state_file: str | Path | None = None) -> dict[str, Any]:
    """Read current autonomy state for `scope`."""
    resolved_scope = normalize_scope(scope)
    path = resolve_state_path(state_file)
    return _view(_read_raw(path), resolved_scope, path)


def pause(
    *,
    actor: str,
    reason: str = "",
    scope: str | None = None,
    state_file: str | Path | None = None,
    notify_broker: bool = False,
) -> dict[str, Any]:
    """Pause autonomy (drop effective level to `explain`) and append an audit record."""
    actor_clean = str(actor or "").strip()
    actor_kind = classify_actor(actor_clean)
    _check_admin(actor_clean)
    resolved_scope = normalize_scope(scope)
    path = resolve_state_path(state_file)
    now_iso = _utc_now()
    now_epoch = int(time.time())
    with _state_lock(path):
        state = _read_raw(path)
        if resolved_scope == SCOPE_GLOBAL:
            before = state.get("level") if state.get("level") in VALID_LEVELS else DEFAULT_LEVEL
            if not state.get("paused"):
                state["previous_level"] = before
            state["level"] = LEVEL_EXPLAIN
            state["paused"] = True
            state["paused_by"] = actor_clean
            state["paused_at"] = now_iso
            state["pause_reason"] = str(reason or "").strip()[:MAX_REASON_CHARS]
            state["set_by"] = actor_clean
            state["set_at"] = now_epoch
            state.setdefault("kinds", {})
        else:
            scopes = dict(state.get("scopes")) if isinstance(state.get("scopes"), Mapping) else {}
            entry = dict(scopes.get(resolved_scope)) if isinstance(scopes.get(resolved_scope), Mapping) else {}
            before = entry.get("level") if entry.get("level") in VALID_LEVELS else (
                state.get("level") if state.get("level") in VALID_LEVELS else DEFAULT_LEVEL
            )
            if not entry.get("paused"):
                entry["previous_level"] = before
            entry.update({
                "level": LEVEL_EXPLAIN,
                "paused": True,
                "paused_by": actor_clean,
                "paused_at": now_iso,
                "pause_reason": str(reason or "").strip()[:MAX_REASON_CHARS],
            })
            scopes[resolved_scope] = entry
            state["scopes"] = scopes
        _append_audit(
            state,
            action=ACTION_PAUSE,
            scope=resolved_scope,
            actor=actor_clean,
            actor_kind=actor_kind,
            reason=reason,
            before_level=before,
            after_level=LEVEL_EXPLAIN,
            now_iso=now_iso,
        )
        _write_atomic(path, state)
    result = _view(state, resolved_scope, path)
    if notify_broker and resolved_scope == SCOPE_GLOBAL:
        result["broker_reported"] = _report_to_broker(LEVEL_EXPLAIN)
    return result


def resume(
    *,
    actor: str,
    reason: str = "",
    scope: str | None = None,
    level: str | None = None,
    state_file: str | Path | None = None,
    notify_broker: bool = False,
) -> dict[str, Any]:
    """Resume autonomy from pause, restoring `previous_level` or `level`."""
    actor_clean = str(actor or "").strip()
    actor_kind = classify_actor(actor_clean)
    _check_admin(actor_clean)
    resolved_scope = normalize_scope(scope)
    if level is not None and level not in VALID_LEVELS:
        raise AutonomyError(f"level must be one of {', '.join(VALID_LEVELS)}")
    path = resolve_state_path(state_file)
    now_iso = _utc_now()
    now_epoch = int(time.time())
    with _state_lock(path):
        state = _read_raw(path)
        if resolved_scope == SCOPE_GLOBAL:
            before = state.get("level") if state.get("level") in VALID_LEVELS else DEFAULT_LEVEL
            prev = state.get("previous_level") if state.get("previous_level") in VALID_LEVELS else DEFAULT_LEVEL
            after = level or prev
            state["level"] = after
            state["paused"] = False
            state["paused_by"] = ""
            state["paused_at"] = ""
            state["pause_reason"] = ""
            state["set_by"] = actor_clean
            state["set_at"] = now_epoch
            state.setdefault("kinds", {})
        else:
            scopes = dict(state.get("scopes")) if isinstance(state.get("scopes"), Mapping) else {}
            entry = dict(scopes.get(resolved_scope)) if isinstance(scopes.get(resolved_scope), Mapping) else {}
            before = entry.get("level") if entry.get("level") in VALID_LEVELS else DEFAULT_LEVEL
            prev = entry.get("previous_level") if entry.get("previous_level") in VALID_LEVELS else DEFAULT_LEVEL
            after = level or prev
            entry.update({"level": after, "paused": False, "paused_by": "", "paused_at": "", "pause_reason": ""})
            scopes[resolved_scope] = entry
            state["scopes"] = scopes
        _append_audit(
            state,
            action=ACTION_RESUME,
            scope=resolved_scope,
            actor=actor_clean,
            actor_kind=actor_kind,
            reason=reason,
            before_level=before,
            after_level=after,
            now_iso=now_iso,
        )
        _write_atomic(path, state)
    result = _view(state, resolved_scope, path)
    if notify_broker and resolved_scope == SCOPE_GLOBAL:
        result["broker_reported"] = _report_to_broker(result["effective_level"])
    return result


def set_level(
    *,
    level: str,
    actor: str,
    reason: str = "",
    scope: str | None = None,
    state_file: str | Path | None = None,
    notify_broker: bool = False,
) -> dict[str, Any]:
    """Explicitly set autonomy level (`explain`, `propose`, or `automerge`)."""
    cleaned_level = str(level or "").strip().lower()
    if cleaned_level not in VALID_LEVELS:
        raise AutonomyError(f"level must be one of {', '.join(VALID_LEVELS)}")
    actor_clean = str(actor or "").strip()
    actor_kind = classify_actor(actor_clean)
    _check_admin(actor_clean)
    resolved_scope = normalize_scope(scope)
    path = resolve_state_path(state_file)
    now_iso = _utc_now()
    now_epoch = int(time.time())
    with _state_lock(path):
        state = _read_raw(path)
        if resolved_scope == SCOPE_GLOBAL:
            before = state.get("level") if state.get("level") in VALID_LEVELS else DEFAULT_LEVEL
            state["level"] = cleaned_level
            if cleaned_level != LEVEL_EXPLAIN:
                state["paused"] = False
            state["set_by"] = actor_clean
            state["set_at"] = now_epoch
            state.setdefault("kinds", {})
        else:
            scopes = dict(state.get("scopes")) if isinstance(state.get("scopes"), Mapping) else {}
            entry = dict(scopes.get(resolved_scope)) if isinstance(scopes.get(resolved_scope), Mapping) else {}
            before = entry.get("level") if entry.get("level") in VALID_LEVELS else DEFAULT_LEVEL
            entry["level"] = cleaned_level
            if cleaned_level != LEVEL_EXPLAIN:
                entry["paused"] = False
            scopes[resolved_scope] = entry
            state["scopes"] = scopes
        _append_audit(
            state,
            action=ACTION_SET,
            scope=resolved_scope,
            actor=actor_clean,
            actor_kind=actor_kind,
            reason=reason,
            before_level=before,
            after_level=cleaned_level,
            now_iso=now_iso,
        )
        _write_atomic(path, state)
    result = _view(state, resolved_scope, path)
    if notify_broker and resolved_scope == SCOPE_GLOBAL:
        result["broker_reported"] = _report_to_broker(cleaned_level)
    return result
