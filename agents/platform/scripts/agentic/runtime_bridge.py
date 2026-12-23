"""Runtime bridge wiring P1 signals and P5 outcome ledger onto Session KV.

By default isolates signals state and the outcome ledger into sibling SQLite
databases (``signals_storm.db`` and ``outcome_ledger.db``) beside
``session_kv.db`` on the ``system-metadata`` PVC; set ``AGENTIC_SHARED_DB=1``
or ``AGENTIC_ISOLATE_DBS=0`` to share ``session_kv.db``.
"""

from __future__ import annotations

import copy
import functools
import json
import math
import os
import sqlite3
import threading
import time
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from agentic.capabilities import loader as cap_loader, runner as cap_runner, schema as cap_schema
from agentic.ledger import activity, aggregator, evidence, refinement, schema as ledger_schema, store as ledger_store
from agentic.ledger.store import OutcomeStore
from agentic.signals.adapters import AdapterError, list_adapters, normalize_payload_with_meta
from agentic.signals.recorder import command_runner_from_sandbox_exec, list_snapshots
from agentic.signals.schema import (
    DECISION_RATE_LIMITED,
    EMIT_ENVELOPE_DECISIONS,
    KIND_PR_EVENT,
    SELF_BRANCH_PREFIXES,
    STATE_FIRING,
    compute_episode_key,
    is_dns_label,
)
from agentic.signals.server import (
    ALLOWED_SIGNAL_AUTH_HEADERS as ALLOWED_SIGNAL_AUTH_HEADERS,
    ServerConfig,
    SignalAuthError as SignalAuthError,
    SignalProcessor,
    SourceConfig,
    allowed_delegates_for_source,
    enforce_request_auth,
    format_ingest_response,
    load_server_config,
)
from agentic.signals.storm import StormConfig, StormController

SIGNALS_CONFIG_FILE_ENV = "SIGNALS_CONFIG_FILE"
DEFAULT_SIGNALS_CONFIG_PATH = "/etc/kube-agents-signals/signals.yaml"
CAPABILITIES_DIR_ENV = "CAPABILITIES_DIR"
DEFAULT_CAPABILITIES_DIRS = (
    "/opt/data/profiles/platform/capabilities",
    "/opt/platform-template/capabilities",
)
PRIMARY_PR_GATE_PACKS = ("gke-change-impact-preflight", "iac-pr-risk-gate")
LEDGER_HOST_MONTHLY_USD_ENV = "VALUE_LEDGER_HOST_MONTHLY_USD"
SHARED_DB_ENV = "AGENTIC_SHARED_DB"
ISOLATE_DBS_ENV = "AGENTIC_ISOLATE_DBS"
SESSION_KV_DB_FILENAME = "session_kv.db"
SIGNALS_DB_FILENAME = "signals_storm.db"
LEDGER_DB_FILENAME = "outcome_ledger.db"
DEFAULT_SNAPSHOTS_SUBDIR = "snapshots"
VALUE_CACHE_TTL_SECONDS = 30.0
DEFAULT_MAX_PR_MATCHED_PACKS = 20
DEFAULT_MAX_PR_FILTERED_PACKS = 10
DEFAULT_MAX_EVENT_MATCHED_PACKS = 8
MAX_SHARD_SCAN_RUNS = 200
MAX_SIGNAL_BODY_BYTES = 1_048_576
DEFAULT_SIGNAL_SKILL = "cross-plane-investigator"
SIGNAL_KIND_SKILLS: dict[str, str] = {
    "advisory": "impact-advisor",
    "pr-event": "change-impact-reviewer",
    "drift": "conformance-auditor",
}

_CACHE_LOCK = threading.Lock()
_STORE_CACHE: dict[str, OutcomeStore] = {}
_SIGNAL_CACHE: dict[tuple[str, str, float], tuple[ServerConfig, SignalProcessor]] = {}
_PACKS_CACHE: dict[str, dict[str, cap_loader.LoadedPack]] = {}
_VALUE_SUMMARY_CACHE: dict[tuple[str, int, float, str | None], tuple[float, dict[str, Any]]] = {}
_VALUE_REFINEMENTS_CACHE: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
_VALUE_CACHE_GEN: dict[str, int] = {}
_DEFAULT_SNAPSHOT_RUNNER: Any = None


def set_default_snapshot_runner(command_runner: Any) -> None:
    """Register the process-wide snapshot command runner (e.g. sandbox_exec.run wrapper)."""
    global _DEFAULT_SNAPSHOT_RUNNER
    with _CACHE_LOCK:
        _DEFAULT_SNAPSHOT_RUNNER = command_runner
        for _, proc in _SIGNAL_CACHE.values():
            proc.snapshot_runner = command_runner


def get_default_snapshot_runner() -> Any:
    """Return the currently registered default snapshot command runner, or None."""
    with _CACHE_LOCK:
        return _DEFAULT_SNAPSHOT_RUNNER


make_sandbox_snapshot_runner = command_runner_from_sandbox_exec


def reset_caches() -> None:
    """Clear cached OutcomeStore, SignalProcessor, value, and capability pack caches (for tests)."""
    global _DEFAULT_SNAPSHOT_RUNNER
    with _CACHE_LOCK:
        _DEFAULT_SNAPSHOT_RUNNER = None
        for store in _STORE_CACHE.values():
            close_fn = getattr(store, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        _STORE_CACHE.clear()
        closed_storms: set[int] = set()
        for _, proc in _SIGNAL_CACHE.values():
            if id(proc.storm) not in closed_storms:
                closed_storms.add(id(proc.storm))
                proc.storm.close()
        _SIGNAL_CACHE.clear()
        _PACKS_CACHE.clear()
        _VALUE_SUMMARY_CACHE.clear()
        _VALUE_REFINEMENTS_CACHE.clear()
        _VALUE_CACHE_GEN.clear()


def _should_isolate_db(base_path: Path) -> bool:
    if os.environ.get(SHARED_DB_ENV, "").strip() == "1":
        return False
    if os.environ.get(ISOLATE_DBS_ENV, "1").strip() == "0":
        return False
    return base_path.name == SESSION_KV_DB_FILENAME


def resolve_signals_db_path(db_path: str | Path) -> Path:
    """Return the SQLite path for signals storm state (sibling DB when isolated)."""
    base = Path(db_path).resolve()
    if _should_isolate_db(base):
        return base.parent / SIGNALS_DB_FILENAME
    return base


def resolve_ledger_db_path(db_path: str | Path) -> Path:
    """Return the SQLite path for the outcome ledger (sibling DB when isolated)."""
    return ledger_store.resolve_ledger_db_path(db_path)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table,),
    ).fetchone()
    return row is not None


def _table_has_rows(conn: sqlite3.Connection, table: str) -> bool:
    if not _table_exists(conn, table):
        return False
    return conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None


def _migrate_legacy_ledger(base_path: Path, target_path: Path, store: OutcomeStore) -> dict[str, Any]:
    """Atomically migrate legacy ledger tables from session_kv.db into the sibling ledger DB."""
    return ledger_store.migrate_legacy_ledger(base_path, target_path, store)


def _migrate_legacy_signals(base_path: Path, target_path: Path) -> None:
    """Copy non-empty legacy signal tables from session_kv.db into an empty sibling storm DB."""
    if base_path == target_path or not base_path.is_file():
        return
    try:
        if base_path.stat().st_size == 0:
            return
        with closing(sqlite3.connect(str(target_path), timeout=2.0)) as dst:
            if _table_has_rows(dst, "episodes") or _table_has_rows(dst, "stats"):
                return
            with closing(sqlite3.connect(f"{base_path.as_uri()}?mode=ro", uri=True, timeout=2.0)) as src:
                if not (_table_has_rows(src, "episodes") or _table_has_rows(src, "stats")):
                    return
                dst.execute("BEGIN IMMEDIATE")
                try:
                    for table in ("episodes", "source_events", "stats"):
                        if not _table_exists(src, table) or not _table_exists(dst, table):
                            continue
                        src_cols = [str(r[1]) for r in src.execute(f"PRAGMA table_info({table})").fetchall()]
                        dst_cols = {str(r[1]) for r in dst.execute(f"PRAGMA table_info({table})").fetchall()}
                        common = [c for c in src_cols if c in dst_cols]
                        if not common:
                            continue
                        col_sql = ", ".join(common)
                        placeholders = ", ".join("?" for _ in common)
                        data = src.execute(f"SELECT {col_sql} FROM {table}").fetchall()
                        if data:
                            dst.executemany(
                                f"INSERT OR IGNORE INTO {table} ({col_sql}) VALUES ({placeholders})",
                                data,
                            )
                    dst.execute("COMMIT")
                except Exception:
                    if dst.in_transaction:
                        dst.execute("ROLLBACK")
                    raise
    except (OSError, sqlite3.Error):
        return


def default_host_monthly_usd() -> float:
    return aggregator.default_host_monthly_usd(LEDGER_HOST_MONTHLY_USD_ENV)


def get_outcome_store(db_path: str | Path) -> OutcomeStore:
    base = Path(db_path).resolve()
    target = resolve_ledger_db_path(base)
    key = str(target)
    with _CACHE_LOCK:
        store = _STORE_CACHE.get(key)
        if store is None:
            store = OutcomeStore(key)
            _migrate_legacy_ledger(base, target, store)
            _STORE_CACHE[key] = store
        return store


def _default_snapshot_dir(resolved_signals_db: Path, config: ServerConfig) -> Path:
    if config.snapshot_dir and config.snapshot_dir.strip():
        return Path(config.snapshot_dir)
    return resolved_signals_db.parent / DEFAULT_SNAPSHOTS_SUBDIR


def _effective_capture_live(
    config: ServerConfig,
    src_cfg: SourceConfig | None,
    capture_live: bool | None,
    effective_runner: Any,
) -> bool:
    if capture_live is not None:
        return bool(capture_live)
    if src_cfg is not None and src_cfg.capture_live is not None:
        return bool(src_cfg.capture_live)
    if config.capture_live_explicit:
        return bool(config.capture_live)
    return effective_runner is not None


def get_signal_runtime(
    db_path: str | Path,
    config_path: str | Path | None = None,
) -> tuple[ServerConfig, SignalProcessor]:
    base = Path(db_path).resolve()
    target = resolve_signals_db_path(base)
    resolved_db = str(target)
    cfg_raw = str(config_path) if config_path else os.environ.get(SIGNALS_CONFIG_FILE_ENV, "").strip()
    if not cfg_raw and config_path is None and Path(DEFAULT_SIGNALS_CONFIG_PATH).is_file():
        cfg_raw = DEFAULT_SIGNALS_CONFIG_PATH
    cfg_mtime = 0.0
    if cfg_raw:
        try:
            cfg_mtime = Path(cfg_raw).stat().st_mtime
        except OSError:
            cfg_mtime = -1.0
    cache_key = (resolved_db, cfg_raw, cfg_mtime)
    with _CACHE_LOCK:
        cached = _SIGNAL_CACHE.get(cache_key)
        if cached is not None:
            return cached
        config = load_server_config(cfg_raw) if cfg_raw else ServerConfig()
        adapters_dirs = [Path(config.adapters_dir)] if config.adapters_dir else []
        snapshots_dirs = [Path(config.snapshots_dir)] if config.snapshots_dir else []
        storm_cfg = StormConfig(
            dedup_window_seconds=config.dedup_window_seconds,
            fold_window_seconds=config.fold_window_seconds,
            resolved_window_seconds=config.resolved_window_seconds,
            budget_per_hour=config.default_budget_per_hour,
            per_cluster_budget_per_hour=config.per_cluster_budget_per_hour,
            fleet_budget_per_hour=config.fleet_budget_per_hour,
            resolved_budget_per_hour=config.resolved_budget_per_hour,
            fleet_resolved_budget_per_hour=config.fleet_resolved_budget_per_hour,
            correlation_window_seconds=config.correlation_window_seconds,
            cluster_correlation_threshold=config.cluster_correlation_threshold,
            retention_seconds=config.retention_seconds,
            stale_firing_retention_seconds=config.stale_firing_retention_seconds,
            info_retention_seconds=config.info_retention_seconds,
            max_episodes=config.max_episodes,
            platform_only=config.platform_only,
            escalate_owned_critical=config.escalate_owned_critical,
            platform_namespaces=config.platform_namespaces,
            platform_owners=config.platform_owners,
        )
        stale_keys = [
            key
            for key in _SIGNAL_CACHE
            if key[0] == resolved_db and key != cache_key
        ]
        reused_storm: StormController | None = None
        for stale in stale_keys:
            _, old_proc = _SIGNAL_CACHE.pop(stale)
            if reused_storm is None and not getattr(old_proc.storm, "_closed", False):
                reused_storm = old_proc.storm
            elif old_proc.storm is not reused_storm:
                old_proc.storm.close()
        if reused_storm is not None:
            reused_storm.update_config(storm_cfg)
            storm = reused_storm
        else:
            storm = StormController(db_path=resolved_db, config=storm_cfg)
            _migrate_legacy_signals(base, target)
        processor = SignalProcessor(
            storm,
            repo_dir=config.repo_dir or None,
            routing_config=config.routing,
            snapshot_dir=_default_snapshot_dir(target, config),
            adapters_dirs=adapters_dirs,
            snapshots_dirs=snapshots_dirs,
            default_profile=config.profile,
            default_delivery_mode=config.delivery_mode,
            default_context=config.kube_context,
            command_runner=_DEFAULT_SNAPSHOT_RUNNER,
        )
        _SIGNAL_CACHE[cache_key] = (config, processor)
        return config, processor


def should_capture_live(
    db_path: str | Path,
    source: str,
    *,
    config_path: str | Path | None = None,
    command_runner: Any = None,
) -> tuple[bool, str, str]:
    """Return (capture_live, adapter_name, kube_context) configured for source."""
    if not is_dns_label(source):
        return False, "", ""
    config, processor = get_signal_runtime(db_path, config_path=config_path)
    effective_runner = (
        command_runner if command_runner is not None else processor.snapshot_runner
    )
    src_cfg = config.sources.get(source)
    if src_cfg is not None:
        enabled = _effective_capture_live(config, src_cfg, None, effective_runner)
        return enabled, src_cfg.adapter, src_cfg.kube_context
    if config.sources:
        return False, "", ""
    return _effective_capture_live(config, None, None, effective_runner), source, ""


def capture_signal_snapshot(
    db_path: str | Path,
    signal: dict[str, Any],
    *,
    adapter_name: str = "",
    context: str = "",
    config_path: str | Path | None = None,
    command_runner: Any = None,
) -> dict[str, Any] | None:
    """Capture a snapshot for a previously dispatched signal (e.g. from a background task)."""
    _, processor = get_signal_runtime(db_path, config_path=config_path)
    return processor.capture_snapshot_for_signal(
        signal,
        adapter_name=adapter_name,
        context=context,
        command_runner=command_runner,
    )


def set_episode_session(
    db_path: str | Path,
    episode_key: str,
    session_id: str,
    *,
    config_path: str | Path | None = None,
) -> bool:
    """Persist session_id against an episode_key in the signals storm database."""
    _, processor = get_signal_runtime(db_path, config_path=config_path)
    return processor.storm.set_episode_session(episode_key, session_id)


def get_episode_session(
    db_path: str | Path,
    episode_key: str,
    *,
    config_path: str | Path | None = None,
) -> str:
    """Return the stored session_id for an episode_key, or empty string."""
    _, processor = get_signal_runtime(db_path, config_path=config_path)
    return processor.storm.get_episode_session(episode_key)


def get_episode(
    db_path: str | Path,
    episode_key: str,
    *,
    config_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Return the stored episode dict for episode_key, or None."""
    _, processor = get_signal_runtime(db_path, config_path=config_path)
    return processor.storm.get_episode(episode_key)


def ingest_signal(
    db_path: str | Path,
    source: str,
    payload: Any,
    *,
    config_path: str | Path | None = None,
    capture_live: bool | None = None,
    max_items: int | None = None,
    headers: Mapping[str, str] | None = None,
    raw_body: bytes | None = None,
    command_runner: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], int | None]:
    """Normalize, authenticate, storm-control, and format an inbound webhook signal."""
    if not is_dns_label(source):
        raise AdapterError(f"invalid signal source name: {source!r}")
    config, processor = get_signal_runtime(db_path, config_path=config_path)
    effective_runner = (
        command_runner if command_runner is not None else processor.snapshot_runner
    )
    src_cfg = config.sources.get(source)
    if src_cfg is not None:
        enforce_request_auth(src_cfg.auth, headers, raw_body)
        effective_capture = _effective_capture_live(
            config, src_cfg, capture_live, effective_runner
        )
        results, dropped_count = processor.process_payload_with_meta(
            adapter_name=src_cfg.adapter,
            source=src_cfg.name,
            payload=payload,
            capture_live=effective_capture,
            budget_per_hour=src_cfg.budget_per_hour,
            platform_only=src_cfg.platform_only,
            fan_out_mode=src_cfg.fan_out_mode,
            max_items=src_cfg.max_items if max_items is None else max_items,
            context=src_cfg.kube_context,
            profile=src_cfg.profile,
            delivery_mode=src_cfg.delivery_mode,
            allowed_delegates=allowed_delegates_for_source(config, src_cfg),
            command_runner=command_runner,
        )
    else:
        if config.sources:
            raise AdapterError(f"unknown signal source: {source!r}")
        effective_capture = _effective_capture_live(
            config, None, capture_live, effective_runner
        )
        results, dropped_count = processor.process_payload_with_meta(
            adapter_name=source,
            source=source,
            payload=payload,
            capture_live=effective_capture,
            max_items=max_items,
            command_runner=command_runner,
        )
    body = format_ingest_response(results, dropped_count=dropped_count)
    retry_after: int | None = None
    if results and all(entry.get("decision") == DECISION_RATE_LIMITED for entry in results):
        retry_after = max(int(entry.get("retry_after_seconds", 1)) for entry in results)
    return results, body, retry_after


def capture_snapshot_only_signal(
    db_path: str | Path,
    source: str,
    payload: Any,
    *,
    config_path: str | Path | None = None,
    command_runner: Any = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Normalize one signal and capture its snapshot synchronously without storm dispatch."""
    if not is_dns_label(source):
        raise AdapterError(f"invalid signal source name: {source!r}")
    config, processor = get_signal_runtime(db_path, config_path=config_path)
    src_cfg = config.sources.get(source)
    if src_cfg is None and config.sources and source != "k8s-event":
        raise AdapterError(f"unknown signal source: {source!r}")
    adapter_name = src_cfg.adapter if src_cfg is not None else source
    adapter = processor.get_adapter(adapter_name)
    signals, _ = normalize_payload_with_meta(
        adapter,
        payload,
        source=src_cfg.name if src_cfg is not None else source,
        fan_out_mode=src_cfg.fan_out_mode if src_cfg is not None else None,
        extra_dirs=processor.adapters_dirs,
        max_items=1,
        adapter_loader=processor.get_adapter,
        allowed_delegates=allowed_delegates_for_source(config, src_cfg) if src_cfg is not None else None,
    )
    if not signals:
        return None, None
    sig = signals[0]
    kube_ctx = src_cfg.kube_context if src_cfg is not None else ""
    snapshot = processor.capture_snapshot_for_signal(
        sig,
        adapter=adapter,
        context=kube_ctx,
        command_runner=command_runner,
    )
    return sig, snapshot


def signal_stats(
    db_path: str | Path,
    *,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    config, processor = get_signal_runtime(db_path, config_path=config_path)
    return {
        "sources": sorted(config.sources),
        "adapters": [entry["name"] for entry in list_adapters(processor.adapters_dirs)],
        "snapshots": [entry["name"] for entry in list_snapshots(processor.snapshots_dirs)],
        "stats": processor.storm.stats(),
    }


def _resolve_capabilities_dir(builtin_dir: str | Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if builtin_dir is not None and str(builtin_dir).strip():
        candidates.append(Path(builtin_dir))
    env_dir = os.environ.get(CAPABILITIES_DIR_ENV, "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.extend(Path(p) for p in DEFAULT_CAPABILITIES_DIRS)
    candidates.append(cap_schema.default_builtin_dir())
    for cand in candidates:
        if cand.is_dir():
            return cand.resolve()
    return None


def get_capability_packs(builtin_dir: str | Path | None = None) -> dict[str, cap_loader.LoadedPack]:
    resolved = _resolve_capabilities_dir(builtin_dir)
    if resolved is None:
        return {}
    key = str(resolved)
    with _CACHE_LOCK:
        cached = _PACKS_CACHE.get(key)
        if cached is not None:
            return cached
        try:
            packs = cap_loader.discover_packs(builtin_dir=resolved, check_reference_files=False)
        except Exception:
            packs = {}
        _PACKS_CACHE[key] = packs
        return packs


def _pack_summary(pack: cap_loader.LoadedPack) -> dict[str, Any]:
    ver = pack.data.get("verification") or {}
    meta = pack.data.get("metadata") or {}
    return {
        "name": pack.name,
        "skill": str(pack.data.get("skill") or DEFAULT_SIGNAL_SKILL),
        "mode": str(ver.get("mode") or "advisory"),
        "proactive_issue": bool(meta.get("proactive_issue")),
    }


def _match_single_segment(pat: str, text: str) -> bool:
    """Linear-time two-pointer wildcard matcher for a single path segment (* and ?)."""
    if pat == "*":
        return True
    if "*" not in pat and "?" not in pat:
        return pat == text
    if "?" not in pat:
        if pat.startswith("*") and pat.endswith("*") and pat.count("*") == 2:
            return pat[1:-1] in text
        if pat.startswith("*") and pat.count("*") == 1:
            return text.endswith(pat[1:])
        if pat.endswith("*") and pat.count("*") == 1:
            return text.startswith(pat[:-1])
    pi = ti = 0
    star_pi = -1
    star_ti = 0
    plen, tlen = len(pat), len(text)
    while ti < tlen:
        if pi < plen and pat[pi] == "*":
            star_pi = pi
            star_ti = ti
            pi += 1
        elif pi < plen and (pat[pi] == "?" or pat[pi] == text[ti]):
            pi += 1
            ti += 1
        elif star_pi != -1:
            pi = star_pi + 1
            star_ti += 1
            ti = star_ti
        else:
            return False
    while pi < plen and pat[pi] == "*":
        pi += 1
    return pi == plen


class _GlobMatcher:
    """Non-backtracking segment-level glob matcher compatible with .match(path)."""

    __slots__ = ("_segments", "_match_all", "_substring_dir")

    def __init__(self, pattern: str) -> None:
        cleaned = pattern.strip().lstrip("/")
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        raw_parts = [part for part in cleaned.split("/") if part]
        collapsed: list[str] = []
        for part in raw_parts:
            if part == "**" and collapsed and collapsed[-1] == "**":
                continue
            collapsed.append(part)
        # Preserve trailing '/**' semantics (requires at least one child segment).
        if len(collapsed) >= 2 and collapsed[-1] == "**":
            collapsed[-1] = "*"
            collapsed.append("**")
        self._segments = tuple(collapsed)
        self._match_all = self._segments == ("**",)
        self._substring_dir: str | None = None
        if (
            len(raw_parts) == 3
            and raw_parts[0] == "**"
            and raw_parts[2] == "**"
            and len(raw_parts[1]) > 2
            and raw_parts[1].startswith("*")
            and raw_parts[1].endswith("*")
            and raw_parts[1].count("*") == 2
            and "?" not in raw_parts[1]
        ):
            self._substring_dir = raw_parts[1][1:-1]

    def match(self, path: str) -> bool:
        if not path:
            return not self._segments
        if self._match_all:
            return True
        if self._substring_dir is not None:
            slash_idx = path.rfind("/")
            if slash_idx == -1:
                return False
            return self._substring_dir in path[:slash_idx]
        path_segs = [seg for seg in path.split("/") if seg]
        if not path_segs:
            return not self._segments
        pat_segs = self._segments
        pi = si = 0
        star_pi = -1
        star_si = 0
        plen, slen = len(pat_segs), len(path_segs)
        while si < slen:
            if pi < plen and pat_segs[pi] == "**":
                star_pi = pi
                star_si = si
                pi += 1
            elif pi < plen and _match_single_segment(pat_segs[pi], path_segs[si]):
                pi += 1
                si += 1
            elif star_pi != -1:
                pi = star_pi + 1
                star_si += 1
                si = star_si
            else:
                return False
        while pi < plen and pat_segs[pi] == "**":
            pi += 1
        return pi == plen


@functools.lru_cache(maxsize=512)
def _compile_glob_pattern(pattern: str) -> _GlobMatcher:
    return _GlobMatcher(pattern)


def _normalize_repo_path(raw: str) -> str:
    cleaned = raw.strip().lstrip("/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _extract_changed_files(signal: dict[str, Any]) -> list[str] | None:
    labels = signal.get("labels") if isinstance(signal.get("labels"), dict) else {}
    annotations = signal.get("annotations") if isinstance(signal.get("annotations"), dict) else {}
    raw: Any = None
    present = False
    for container in (signal, labels, annotations):
        if "changed_files" in container and container["changed_files"] is not None:
            raw = container["changed_files"]
            present = True
            break
    if not present:
        return None
    items: list[Any]
    if isinstance(raw, (list, tuple, set)):
        items = list(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                items = parsed if isinstance(parsed, list) else []
            except ValueError:
                items = [part for part in text.split(",")]
        else:
            items = [part for part in text.split(",")]
    else:
        return []
    return [_normalize_repo_path(str(item)) for item in items if str(item).strip()]


def _pr_trigger_matches(pr_cfg: Any, changed_files: list[str] | None) -> bool:
    if isinstance(pr_cfg, bool):
        return pr_cfg
    if isinstance(pr_cfg, dict):
        if not bool(pr_cfg.get("enabled", False)):
            return False
        paths = pr_cfg.get("paths")
        if not paths or not isinstance(paths, (list, tuple)):
            return True
        if changed_files is None:
            return True
        if not changed_files:
            return False
        patterns = [_compile_glob_pattern(str(p)) for p in paths if str(p).strip()]
        if not patterns:
            return True
        return any(pat.match(path) for path in changed_files for pat in patterns)
    return False


def match_packs_for_signal(
    signal: dict[str, Any],
    *,
    builtin_dir: str | Path | None = None,
    max_packs: int | None = None,
) -> list[dict[str, Any]]:
    """Return ordered built-in capability packs matching a normalized signal."""
    packs = get_capability_packs(builtin_dir)
    if not packs:
        return []
    kind = str(signal.get("kind") or "").strip().lower()
    if kind == "pr-event":
        changed_files = _extract_changed_files(signal)
        ordered: list[dict[str, Any]] = []
        seen: set[str] = set()
        for name in PRIMARY_PR_GATE_PACKS:
            if name in packs:
                pr_cfg = (packs[name].data.get("triggers") or {}).get("pr")
                if _pr_trigger_matches(pr_cfg, changed_files):
                    ordered.append(_pack_summary(packs[name]))
                    seen.add(name)
        for name in sorted(packs):
            if name not in seen:
                pr_cfg = (packs[name].data.get("triggers") or {}).get("pr")
                if _pr_trigger_matches(pr_cfg, changed_files):
                    ordered.append(_pack_summary(packs[name]))
                    seen.add(name)
        default_cap = (
            DEFAULT_MAX_PR_MATCHED_PACKS
            if changed_files is None
            else DEFAULT_MAX_PR_FILTERED_PACKS
        )
        cap = default_cap if max_packs is None else max(1, int(max_packs))
        return ordered[:cap]
    try:
        raw_matches = cap_runner.match_event(signal, packs)
    except Exception:
        return []

    target = signal.get("target") if isinstance(signal.get("target"), dict) else {}
    sig_namespace = str(target.get("namespace") or "").strip().lower()
    filtered_matches: list[dict[str, Any]] = []
    for item in raw_matches:
        kept_rules: list[dict[str, Any]] = []
        for entry in item.get("matched_rules") or []:
            rule = entry.get("rule") if isinstance(entry, dict) else None
            rule_dict = rule if isinstance(rule, dict) else {}
            ns_filter = rule_dict.get("namespaces")
            if isinstance(ns_filter, (list, tuple, set)):
                allowed_ns = {str(ns).strip().lower() for ns in ns_filter if str(ns).strip()}
                if allowed_ns and sig_namespace not in allowed_ns:
                    continue
            kept_rules.append(entry)
        if kept_rules:
            filtered_item = dict(item)
            filtered_item["matched_rules"] = kept_rules
            filtered_matches.append(filtered_item)

    def _specificity(item: dict[str, Any]) -> tuple[int, str]:
        rules = [r.get("rule") or {} for r in item.get("matched_rules") or []]
        has_state_or_reason = any(
            rule.get("reason")
            or rule.get("reasons")
            or rule.get("reason_regex")
            or rule.get("namespaces")
            or rule.get("state")
            for rule in rules
        )
        return (0 if has_state_or_reason else 1, str(item.get("name") or ""))

    filtered_matches.sort(key=_specificity)
    matched = [_pack_summary(packs[m["name"]]) for m in filtered_matches if m.get("name") in packs]
    cap = DEFAULT_MAX_EVENT_MATCHED_PACKS if max_packs is None else max(1, int(max_packs))
    return matched[:cap]


def dispatchable_entries(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for entry in results:
        if entry.get("decision") not in EMIT_ENVELOPE_DECISIONS:
            continue
        sig = entry.get("signal") or {}
        if str(sig.get("kind") or "").strip().lower() == KIND_PR_EVENT:
            if str(sig.get("state") or "").strip().lower() != STATE_FIRING:
                continue
            labels = sig.get("labels") or {}
            head_ref = str(labels.get("head_ref") or (sig.get("target") or {}).get("workload") or "")
            if head_ref.startswith(SELF_BRANCH_PREFIXES):
                repo = str(labels.get("repo") or "").strip().lower()
                head_repo = str(labels.get("head_repo") or "").strip().lower()
                if head_repo and repo and head_repo == repo:
                    continue
        kept.append(entry)
    return kept


def correlation_escalation_entries(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return folded entries that crossed a cross-cluster correlation threshold or milestone."""
    return [
        entry
        for entry in results
        if entry.get("correlation_escalated") and entry.get("parent_episode_key")
    ]


def has_recent_pr_event(
    db_path: str | Path | None,
    repo: str,
    pr_number: int | str,
    head_sha: str,
    *,
    max_age_seconds: float = 900.0,
    now: float | None = None,
) -> bool:
    """Return True if a firing ``pr-event`` for ``repo#pr@sha`` was recorded recently.

    Checks both GitHub (``#``) and GitLab (``!``) ``dedupe_id`` templates across
    every active ``pr-event`` source name in ``episodes`` using a strictly
    read-only SQLite connection so the periodic ``pr_risk_gate`` sweep can skip
    in-flight push reviews without duplicating LLM cards or creating files.
    """
    if not db_path or not repo or not head_sha:
        return False
    base = Path(db_path).resolve()
    target = resolve_signals_db_path(base)
    if target.is_file():
        path = target
    elif target != base and base.is_file():
        path = base
    else:
        return False
    cutoff = (time.time() if now is None else float(now)) - max(0.0, float(max_age_seconds))
    dedupe_ids = (f"{repo}#{pr_number}@{head_sha}", f"{repo}!{pr_number}@{head_sha}")
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2.0)
        try:
            sources = [
                str(row[0])
                for row in conn.execute(
                    "SELECT DISTINCT source FROM episodes WHERE kind = ? AND state = ? AND last_seen >= ?",
                    (KIND_PR_EVENT, STATE_FIRING, cutoff),
                ).fetchall()
                if row and row[0]
            ]
            if not sources:
                return False
            keys = [compute_episode_key(KIND_PR_EVENT, src, did) for src in sources for did in dedupe_ids]
            placeholders = ",".join("?" for _ in keys)
            row = conn.execute(
                f"SELECT 1 FROM episodes WHERE episode_key IN ({placeholders}) AND state = ? AND parent_episode_key = '' AND last_seen >= ? LIMIT 1",
                (*keys, STATE_FIRING, cutoff),
            ).fetchone()
            return row is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def skill_for_signal(signal: dict[str, Any], matches: list[dict[str, Any]] | None = None) -> str:
    kind = str(signal.get("kind") or "").strip().lower()
    if kind == "pr-event":
        return "change-impact-reviewer"
    if matches:
        return str(matches[0].get("skill") or DEFAULT_SIGNAL_SKILL)
    return SIGNAL_KIND_SKILLS.get(kind, DEFAULT_SIGNAL_SKILL)


def _invalidate_value_cache(ledger_key: str) -> None:
    with _CACHE_LOCK:
        _VALUE_CACHE_GEN[ledger_key] = _VALUE_CACHE_GEN.get(ledger_key, 0) + 1
        for key in [k for k in _VALUE_SUMMARY_CACHE if k[0] == ledger_key]:
            _VALUE_SUMMARY_CACHE.pop(key, None)
        for key in [k for k in _VALUE_REFINEMENTS_CACHE if k[0] == ledger_key]:
            _VALUE_REFINEMENTS_CACHE.pop(key, None)


def value_summary(
    db_path: str | Path,
    days: int | None = None,
    host_monthly_usd: float | None = None,
    pack: str | None = None,
) -> dict[str, Any]:
    window = (
        aggregator.DEFAULT_SUMMARY_DAYS
        if days is None
        else ledger_schema.validate_window_days(days, "days")
    )
    host_cost = (
        default_host_monthly_usd()
        if host_monthly_usd is None
        else ledger_schema.validate_usd(host_monthly_usd, "host_monthly_usd")
    )
    pack_filter = ledger_schema.validate_pack_filter(pack)
    ledger_key = str(resolve_ledger_db_path(db_path))
    cache_key = (ledger_key, window, host_cost, pack_filter)
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        cached = _VALUE_SUMMARY_CACHE.get(cache_key)
        if cached is not None and (now_mono - cached[0]) < VALUE_CACHE_TTL_SECONDS:
            return copy.deepcopy(cached[1])
        gen = _VALUE_CACHE_GEN.get(ledger_key, 0)
    store = get_outcome_store(db_path)
    result = aggregator.summarize_outcomes(
        store, days=window, host_monthly_usd=host_cost, pack=pack_filter
    )
    # Verified openings are a separate observation, never a pack or a run.
    if pack_filter is None:
        result["proposal_activity"] = activity.summary(db_path, result["window"])
        result["report_sha256"] = evidence.compute_report_sha256(result)
    with _CACHE_LOCK:
        if _VALUE_CACHE_GEN.get(ledger_key, 0) == gen:
            if len(_VALUE_SUMMARY_CACHE) >= 256:
                _VALUE_SUMMARY_CACHE.clear()
            _VALUE_SUMMARY_CACHE[cache_key] = (time.monotonic(), copy.deepcopy(result))
    return result


def value_export(
    db_path: str | Path,
    fmt: str,
    days: int | None = None,
    *,
    pack: str | None = None,
    host_monthly_usd: float | None = None,
) -> tuple[str, str]:
    summary = value_summary(db_path, days=days, host_monthly_usd=host_monthly_usd, pack=pack)
    if fmt == "csv":
        return "text/csv; charset=utf-8", aggregator.format_csv(summary)
    if fmt == "md":
        return "text/markdown; charset=utf-8", aggregator.format_markdown(summary)
    raise ledger_schema.ValidationError(f"unsupported export format: {fmt}")


def value_refinements(db_path: str | Path, days: int | None = None) -> dict[str, Any]:
    window = (
        aggregator.DEFAULT_SUMMARY_DAYS
        if days is None
        else ledger_schema.validate_window_days(days, "days")
    )
    ledger_key = str(resolve_ledger_db_path(db_path))
    cache_key = (ledger_key, window)
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        cached = _VALUE_REFINEMENTS_CACHE.get(cache_key)
        if cached is not None and (now_mono - cached[0]) < VALUE_CACHE_TTL_SECONDS:
            return copy.deepcopy(cached[1])
        gen = _VALUE_CACHE_GEN.get(ledger_key, 0)
    store = get_outcome_store(db_path)
    result = refinement.detect_refinements(store, days=window)
    with _CACHE_LOCK:
        if _VALUE_CACHE_GEN.get(ledger_key, 0) == gen:
            if len(_VALUE_REFINEMENTS_CACHE) >= 256:
                _VALUE_REFINEMENTS_CACHE.clear()
            _VALUE_REFINEMENTS_CACHE[cache_key] = (time.monotonic(), copy.deepcopy(result))
    return result


def value_evidence(db_path: str | Path, run_id: str, fmt: str = "json") -> tuple[str, Any] | None:
    clean_fmt = str(fmt).strip().lower()
    if clean_fmt not in ("json", "md"):
        raise ledger_schema.ValidationError("format must be 'json' or 'md'")
    clean_run_id = ledger_schema.validate_run_id(run_id)
    store = get_outcome_store(db_path)
    record = store.get_run(clean_run_id)
    if record is None:
        return None
    packet = evidence.build_evidence_packet(record)
    if clean_fmt == "md":
        return "text/markdown; charset=utf-8", evidence.format_evidence_markdown(packet)
    return "application/json; charset=utf-8", packet


def value_record(
    db_path: str | Path,
    payload: Any,
    *,
    allow_verified: bool = True,
    untrusted: bool = False,
) -> dict[str, Any]:
    store = get_outcome_store(db_path)
    result = store.record(payload, allow_verified=allow_verified, untrusted=untrusted)
    _invalidate_value_cache(str(resolve_ledger_db_path(db_path)))
    return {"run_id": result["run_id"], "action": result["action"]}


def value_sync_pr_outcome(
    db_path: str | Path,
    repo: str,
    pr_number: int,
    pr_state: str,
    *,
    status: str | None = None,
    merged_at: str | None = None,
    closed_at: str | None = None,
    reverted_at: str | None = None,
    verified_monthly_usd: float | None = None,
    edited_by_human: bool | None = None,
) -> dict[str, Any]:
    store = get_outcome_store(db_path)
    result = store.sync_pr_outcome(
        repo,
        pr_number,
        pr_state,
        status=status,
        merged_at=merged_at,
        closed_at=closed_at,
        reverted_at=reverted_at,
        verified_monthly_usd=verified_monthly_usd,
        edited_by_human=edited_by_human,
    )
    _invalidate_value_cache(str(resolve_ledger_db_path(db_path)))
    return result


def value_update_token_cost(
    db_path: str | Path,
    run_id_or_session_id: str,
    token_cost_usd: float,
    *,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    store = get_outcome_store(db_path)
    result = store.update_run_token_cost(
        run_id_or_session_id,
        token_cost_usd,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        model=model,
    )
    _invalidate_value_cache(str(resolve_ledger_db_path(db_path)))
    return result


_OTEL_COST_ATTR_KEYS = (
    "gen_ai.usage.cost",
    "gen_ai.usage.cost_usd",
    "llm.usage.cost_usd",
    "response_cost",
    "cost_usd",
)
_OTEL_MAX_SPAN_ROWS = 500


def _positive_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if math.isfinite(num) and num > 0.0:
        return num
    return None


def _non_negative_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        num = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return num if num > 0 else 0


def reconcile_session_token_cost(
    db_path: str | Path,
    session_id: str,
    *,
    data_root: str | Path | None = None,
) -> dict[str, Any] | None:
    """Best-effort token-cost lookup for a session from local OTel spans or session metadata.

    Only updates the ledger when a strictly positive finite USD cost is recorded;
    never marks $0.00 or unattributed runs as attributed.
    """
    clean_sid = str(session_id or "").strip()
    if not clean_sid or len(clean_sid) > ledger_schema.MAX_ID_LEN:
        return None

    total_cost = 0.0
    total_in = 0
    total_out = 0
    model_name: str | None = None

    if data_root is not None:
        root = Path(data_root)
        candidates: list[Path] = []
        seen_paths: set[str] = set()
        for rel in (
            root / "hermes_otel_live.db",
            root / "profiles" / "platform" / "hermes_otel_live.db",
            root / "profiles" / "default" / "hermes_otel_live.db",
        ):
            try:
                if not rel.is_file():
                    continue
                resolved = str(rel.resolve())
            except OSError:
                continue
            if resolved not in seen_paths:
                seen_paths.add(resolved)
                candidates.append(Path(resolved))
        escaped_sid = clean_sid.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like_pat = f"%{escaped_sid}%"
        for span_db in candidates:
            try:
                with closing(
                    sqlite3.connect(f"{span_db.as_uri()}?mode=ro", uri=True, timeout=1.0)
                ) as conn:
                    if not _table_exists(conn, "events"):
                        continue
                    rows = conn.execute(
                        "SELECT data FROM events WHERE kind = 'span' AND data LIKE ? ESCAPE '\\' "
                        "ORDER BY rowid DESC LIMIT ?",
                        (like_pat, _OTEL_MAX_SPAN_ROWS),
                    ).fetchall()
            except (OSError, sqlite3.Error):
                continue
            for (raw_data,) in rows:
                if not raw_data:
                    continue
                try:
                    span = json.loads(str(raw_data))
                except (ValueError, TypeError):
                    continue
                if not isinstance(span, dict):
                    continue
                attrs = span.get("attributes")
                if not isinstance(attrs, dict):
                    continue
                span_sid = str(attrs.get("session.id") or attrs.get("session_id") or "").strip()
                if span_sid != clean_sid:
                    continue
                span_cost: float | None = None
                for key in _OTEL_COST_ATTR_KEYS:
                    span_cost = _positive_finite_float(attrs.get(key))
                    if span_cost is not None:
                        break
                if span_cost is None:
                    continue
                total_cost += span_cost
                total_in += _non_negative_int(attrs.get("gen_ai.usage.input_tokens"))
                total_out += _non_negative_int(attrs.get("gen_ai.usage.output_tokens"))
                raw_model = str(attrs.get("gen_ai.request.model") or "").strip()
                if not raw_model:
                    name_str = str(span.get("name") or "")
                    if name_str.startswith("api."):
                        raw_model = name_str[4:].strip()
                if raw_model:
                    model_name = raw_model[: ledger_schema.MAX_ID_LEN]

    if total_cost <= 0.0:
        kv_path = Path(db_path)
        try:
            if kv_path.is_file():
                with closing(
                    sqlite3.connect(f"{kv_path.as_uri()}?mode=ro", uri=True, timeout=1.0)
                ) as conn:
                    if _table_exists(conn, "session_metadata"):
                        row = conn.execute(
                            "SELECT metadata FROM session_metadata WHERE session_id = ? LIMIT 1",
                            (clean_sid,),
                        ).fetchone()
                        if row and row[0]:
                            meta = json.loads(str(row[0]))
                            if isinstance(meta, dict):
                                meta_cost = _positive_finite_float(
                                    meta.get("token_cost_usd") or meta.get("cost_usd")
                                )
                                if meta_cost is not None:
                                    total_cost = meta_cost
                                    total_in = _non_negative_int(meta.get("input_tokens"))
                                    total_out = _non_negative_int(meta.get("output_tokens"))
                                    raw_model = str(meta.get("model") or "").strip()
                                    if raw_model:
                                        model_name = raw_model[: ledger_schema.MAX_ID_LEN]
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return None

    if not math.isfinite(total_cost) or total_cost <= 0.0 or total_cost > ledger_schema.MAX_USD:
        return None
    try:
        return value_update_token_cost(
            db_path,
            clean_sid,
            total_cost,
            input_tokens=total_in if total_in > 0 else None,
            output_tokens=total_out if total_out > 0 else None,
            model=model_name,
        )
    except (ledger_schema.ValidationError, ValueError, OverflowError, sqlite3.Error, OSError):
        return None


def _run_matches_shard(run: dict[str, Any], shard_key: str) -> bool:
    if str(run.get("shard_key") or "").strip() == shard_key:
        return True
    trigger_id = str(run.get("trigger_id") or "").strip()
    if trigger_id == shard_key or trigger_id.endswith((f":{shard_key}", f"/{shard_key}")):
        return True
    scope = run.get("scope") if isinstance(run.get("scope"), dict) else {}
    for field_name in ("shard_key", "shard", "cohort", "repo"):
        if str(scope.get(field_name) or "").strip() == shard_key:
            return True
    return False


def last_run_at(
    db_path: str | Path,
    capability: str,
    shard_key: str = "",
) -> str | None:
    """Return the latest UTC ISO timestamp for capability (and optional shard_key), or None."""
    cap = str(capability or "").strip()
    if not db_path or not cap:
        return None
    base = Path(db_path).resolve()
    target = resolve_ledger_db_path(base)
    if not target.is_file() and not base.is_file():
        return None
    store = get_outcome_store(base)
    shard = str(shard_key or "").strip()
    if not shard:
        rows = store.query_by_capability(cap, limit=1)
        return str(rows[0]["timestamp"]) if rows else None
    rows = store.query_by_capability(cap, limit=MAX_SHARD_SCAN_RUNS)
    for row in rows:
        run_id = str(row.get("run_id") or "")
        if not run_id:
            continue
        run = store.get_run(run_id)
        if run is not None and _run_matches_shard(run, shard):
            return str(row["timestamp"])
    return None
