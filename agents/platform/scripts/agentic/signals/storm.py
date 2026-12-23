"""Persisted storm control: dedup, folding, resolved updates, budgets, platform filter."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypeVar

from agentic.signals.schema import (
    DECISION_DEDUPED,
    DECISION_DISPATCH,
    DECISION_FILTERED,
    DECISION_FOLDED,
    DECISION_RATE_LIMITED,
    DECISION_RESOLVED_UPDATE,
    FOLD_KEY_SEPARATOR,
    KIND_PR_EVENT,
    OWNER_SOURCE_NONE,
    SELF_BRANCH_PREFIXES,
    SEVERITY_CRITICAL,
    SEVERITY_RANK,
    SEVERITY_UNKNOWN,
    STATE_FIRING,
    STATE_INFO,
    STATE_RESOLVED,
    compute_incident_key,
)

STATE_DB_FILENAME = "storm_state.db"
MEMORY_DB_URI = ":memory:"
SQLITE_TIMEOUT_SECONDS = 10.0
SQLITE_BUSY_TIMEOUT_MS = 10000
SQLITE_JOURNAL_SIZE_LIMIT_BYTES = 67_108_864
SQLITE_JOURNAL_MODE_ENV = "SQLITE_JOURNAL_MODE"
DEFAULT_SQLITE_JOURNAL_MODE = "WAL"
ALLOWED_SQLITE_JOURNAL_MODES = frozenset(
    {"DELETE", "TRUNCATE", "PERSIST", "MEMORY", "WAL", "OFF"}
)

DEFAULT_DEDUP_WINDOW_SECONDS = 1800
DEFAULT_FOLD_WINDOW_SECONDS = 900
DEFAULT_RESOLVED_WINDOW_SECONDS = 86400
DEFAULT_BUDGET_PER_HOUR = 60
DEFAULT_PER_CLUSTER_BUDGET_PER_HOUR = 12
DEFAULT_FLEET_BUDGET_PER_HOUR = 240
DEFAULT_RESOLVED_BUDGET_PER_HOUR = 30
DEFAULT_FLEET_RESOLVED_BUDGET_PER_HOUR = 120
DEFAULT_CORRELATION_WINDOW_SECONDS = 300
DEFAULT_CLUSTER_CORRELATION_THRESHOLD = 3
CORRELATION_ESCALATION_MILESTONES = frozenset({10, 50, 100, 250, 500, 1000})
MAX_AFFECTED_CLUSTER_SAMPLE = 20
DEFAULT_MAX_FOLDED_PER_PARENT = 1000
DEFAULT_RETENTION_SECONDS = 604800
DEFAULT_STALE_FIRING_RETENTION_SECONDS = 1_209_600
DEFAULT_INFO_RETENTION_SECONDS = 604800
DEFAULT_MAX_EPISODES = 200_000
DEFAULT_PRUNE_INTERVAL_SECONDS = 60
DEFAULT_PRUNE_BATCH_LIMIT = 1000
DEFAULT_RATE_PRUNE_BATCH_LIMIT = 5000
DEFAULT_STATS_FLUSH_COUNT = 50
DEFAULT_STATS_FLUSH_INTERVAL_SECONDS = 2.0
RATE_WINDOW_SECONDS = 3600
MIN_RETRY_AFTER_SECONDS = 1
_PEEK_CHUNK_SIZE = 500

_T = TypeVar("_T")

METRIC_TOTAL = "total"
METRIC_DECISION_PREFIX = "decision:"
METRIC_SOURCE_PREFIX = "source:"

DEFAULT_PLATFORM_NAMESPACES = frozenset(
    {
        "kube-system",
        "kube-public",
        "kube-node-lease",
        "gke-system",
        "gke-managed-system",
        "gmp-system",
        "gmp-public",
        "gke-gmp-system",
        "gke-managed-filestorecsi",
        "gke-managed-cim",
        "gke-managed-volumepopulator",
        "gke-mcs",
        "config-management-system",
        "config-management-monitoring",
        "cnrm-system",
        "gatekeeper-system",
        "istio-system",
        "cert-manager",
        "external-dns",
        "ingress-nginx",
        "monitoring",
        "kubeagents-system",
    }
)
DEFAULT_PLATFORM_KINDS = frozenset(
    {
        "node",
        "persistentvolume",
        "storageclass",
        "clusterrole",
        "clusterrolebinding",
        "customresourcedefinition",
        "namespace",
        "mutatingwebhookconfiguration",
        "validatingwebhookconfiguration",
        "nodepool",
        "cluster",
    }
)
DEFAULT_PLATFORM_REASONS = frozenset(
    {
        "nodenotready",
        "failedtodrainnode",
        "networknotready",
        "failedscheduling",
        "nodehasdiskpressure",
        "nodehasmemorypressure",
        "nodehaspidpressure",
    }
)
DEFAULT_PLATFORM_OWNER_TOKENS = frozenset(
    {"platform", "infra", "infrastructure", "sre", "cluster-ops", "k8s-platform"}
)
OWNER_TOKEN_SPLIT_CHARS = ("/", "-", "_", ":")

TABLE_DDL_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS episodes (
        episode_key TEXT PRIMARY KEY,
        signal_id TEXT NOT NULL,
        source TEXT NOT NULL,
        kind TEXT NOT NULL,
        adapter TEXT NOT NULL,
        state TEXT NOT NULL,
        severity TEXT NOT NULL,
        fold_key TEXT NOT NULL,
        parent_episode_key TEXT NOT NULL,
        title TEXT NOT NULL,
        first_seen REAL NOT NULL,
        last_seen REAL NOT NULL,
        resolved_at REAL,
        count INTEGER NOT NULL,
        folded_count INTEGER NOT NULL,
        cluster TEXT NOT NULL DEFAULT '',
        incident_key TEXT NOT NULL DEFAULT '',
        affected_clusters_json TEXT NOT NULL DEFAULT '[]',
        affected_cluster_count INTEGER NOT NULL DEFAULT 0,
        session_id TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS source_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        cluster TEXT NOT NULL DEFAULT '',
        ts REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS resolved_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        ts REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stats (
        metric_key TEXT PRIMARY KEY,
        metric_value INTEGER NOT NULL
    )
    """,
)

EPISODES_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("cluster", "TEXT NOT NULL DEFAULT ''"),
    ("incident_key", "TEXT NOT NULL DEFAULT ''"),
    ("affected_clusters_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("affected_cluster_count", "INTEGER NOT NULL DEFAULT 0"),
    ("session_id", "TEXT NOT NULL DEFAULT ''"),
)

SOURCE_EVENTS_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("cluster", "TEXT NOT NULL DEFAULT ''"),
)

INDEX_DDL_STATEMENTS = (
    """
    CREATE INDEX IF NOT EXISTS idx_episodes_fold_state
    ON episodes (fold_key, state, parent_episode_key, last_seen)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_episodes_state_last_seen
    ON episodes (state, last_seen)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_episodes_kind_state_last_seen
    ON episodes (kind, state, last_seen)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_episodes_incident_state
    ON episodes (incident_key, state, last_seen, cluster)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_episodes_incident_cluster
    ON episodes (incident_key, cluster, first_seen)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_episodes_parent
    ON episodes (parent_episode_key, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_episodes_last_seen
    ON episodes (last_seen)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_source_events_source_ts
    ON source_events (source, ts)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_source_events_source_cluster_ts
    ON source_events (source, cluster, ts)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_source_events_ts
    ON source_events (ts)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_resolved_events_source_ts
    ON resolved_events (source, ts)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_resolved_events_ts
    ON resolved_events (ts)
    """,
)

DDL_STATEMENTS = TABLE_DDL_STATEMENTS + INDEX_DDL_STATEMENTS


@dataclass(frozen=True)
class StormConfig:
    """Policy parameters governing storm control and noise filtering."""

    dedup_window_seconds: int = DEFAULT_DEDUP_WINDOW_SECONDS
    fold_window_seconds: int = DEFAULT_FOLD_WINDOW_SECONDS
    resolved_window_seconds: int = DEFAULT_RESOLVED_WINDOW_SECONDS
    budget_per_hour: int = DEFAULT_BUDGET_PER_HOUR
    per_cluster_budget_per_hour: int = DEFAULT_PER_CLUSTER_BUDGET_PER_HOUR
    fleet_budget_per_hour: int = DEFAULT_FLEET_BUDGET_PER_HOUR
    resolved_budget_per_hour: int = DEFAULT_RESOLVED_BUDGET_PER_HOUR
    fleet_resolved_budget_per_hour: int = DEFAULT_FLEET_RESOLVED_BUDGET_PER_HOUR
    correlation_window_seconds: int = DEFAULT_CORRELATION_WINDOW_SECONDS
    cluster_correlation_threshold: int = DEFAULT_CLUSTER_CORRELATION_THRESHOLD
    retention_seconds: int = DEFAULT_RETENTION_SECONDS
    stale_firing_retention_seconds: int = DEFAULT_STALE_FIRING_RETENTION_SECONDS
    info_retention_seconds: int = DEFAULT_INFO_RETENTION_SECONDS
    max_episodes: int = DEFAULT_MAX_EPISODES
    max_folded_per_parent: int = DEFAULT_MAX_FOLDED_PER_PARENT
    prune_interval_seconds: int = DEFAULT_PRUNE_INTERVAL_SECONDS
    prune_batch_limit: int = DEFAULT_PRUNE_BATCH_LIMIT
    platform_only: bool = False
    escalate_owned_critical: bool = False
    platform_namespaces: frozenset[str] = field(
        default_factory=lambda: DEFAULT_PLATFORM_NAMESPACES
    )
    platform_owners: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class StormDecision:
    """Outcome produced by StormController.evaluate for one signal."""

    decision: str
    reason: str
    parent_episode_key: str = ""
    retry_after_seconds: int = 0
    occurrence_count: int = 1
    incident_key: str = ""
    affected_cluster_count: int = 0
    affected_clusters: tuple[str, ...] = ()
    correlation_escalated: bool = False


def _matches_platform_owner(team: str, configured_owners: frozenset[str]) -> bool:
    cleaned = team.strip().lower()
    if not cleaned:
        return False
    if configured_owners:
        return cleaned in {entry.strip().lower() for entry in configured_owners}
    normalized = cleaned
    for sep in OWNER_TOKEN_SPLIT_CHARS:
        normalized = normalized.replace(sep, " ")
    tokens = set(normalized.split())
    return bool(tokens & DEFAULT_PLATFORM_OWNER_TOKENS) or cleaned in DEFAULT_PLATFORM_OWNER_TOKENS


def is_platform_signal(signal: dict[str, Any], config: StormConfig) -> tuple[bool, str]:
    """Classify whether a signal belongs to platform scope under --platform-only.

    Truth table:
    - Platform namespace, cluster-scoped kind, or node-level reason -> keep.
    - Explicit platform owner -> keep.
    - No namespace with cluster/node context -> keep.
    - Non-platform namespace, critical severity, unowned -> keep (safety net).
    - Non-platform namespace, critical severity, app-owned -> keep only if escalate_owned_critical.
    - Non-platform namespace, warning/info/unknown -> filter as app workload noise.
    """
    if str(signal.get("kind") or "").strip().lower() == KIND_PR_EVENT:
        return True, "pull/merge request event"
    target = signal.get("target", {})
    namespace = str(target.get("namespace", "")).strip().lower()
    target_kind = str(target.get("kind", "")).strip().lower()
    reason = str(signal.get("reason", "")).strip().lower()
    cluster = str(target.get("cluster", "")).strip()
    node = str(target.get("node", "")).strip()
    severity = str(signal.get("severity", SEVERITY_UNKNOWN)).strip().lower()
    owner = signal.get("owner", {})
    owner_team = str(owner.get("team", "")).strip()
    owner_source = str(owner.get("source", OWNER_SOURCE_NONE)).strip()

    platform_ns = {ns.strip().lower() for ns in config.platform_namespaces}
    if namespace and namespace in platform_ns:
        return True, "platform namespace"
    if target_kind in DEFAULT_PLATFORM_KINDS:
        return True, "platform resource kind"
    if reason in DEFAULT_PLATFORM_REASONS:
        return True, "platform event reason"
    if _matches_platform_owner(owner_team, config.platform_owners):
        return True, "platform owner"
    if not namespace and (cluster or node):
        return True, "cluster-scoped target"
    has_app_owner = owner_source != OWNER_SOURCE_NONE and bool(owner_team)
    if severity == SEVERITY_CRITICAL:
        if not has_app_owner:
            return True, "unowned critical signal"
        if config.escalate_owned_critical:
            return True, "critical escalation enabled"
        return False, f"app-owned critical signal ({owner_team})"
    if namespace:
        return False, f"app workload namespace {namespace!r} ({severity})"
    if has_app_owner:
        return False, f"app-owned signal ({owner_team})"
    return True, "unscoped platform signal"


def _pr_event_filter_reason(signal: dict[str, Any]) -> str | None:
    """Return a filter reason when a `pr-event` is non-actionable or self-authored.

    Evaluated before episode lookup and hourly budget accounting so metadata-only
    actions (such as `labeled` or `edited`) never consume rate-limit quota or dedup
    a subsequent `ready_for_review` / `opened` webhook at the same commit SHA, and
    so fork PRs carrying a `platform-agent/` branch name are never skipped.
    """
    if str(signal.get("kind") or "").strip().lower() != KIND_PR_EVENT:
        return None
    state = str(signal.get("state") or "").strip().lower()
    if state == STATE_INFO:
        return f"ignored pr-event state {state!r}"
    labels = signal.get("labels") or {}
    head_ref = str(labels.get("head_ref") or (signal.get("target") or {}).get("workload") or "")
    if head_ref.startswith(SELF_BRANCH_PREFIXES):
        repo = str(labels.get("repo") or "").strip().lower()
        head_repo = str(labels.get("head_repo") or "").strip().lower()
        if head_repo and repo and head_repo == repo:
            return "self-authored pr-event branch"
    return None


def is_platform_signal_needs_owner(signal: dict[str, Any], config: StormConfig) -> bool:
    """Return True only when platform_only classification depends on resolving owner."""
    if str(signal.get("kind") or "").strip().lower() == KIND_PR_EVENT:
        return False
    target = signal.get("target") or {}
    namespace = str(target.get("namespace", "")).strip().lower()
    target_kind = str(target.get("kind", "")).strip().lower()
    reason = str(signal.get("reason", "")).strip().lower()
    cluster = str(target.get("cluster", "")).strip()
    node = str(target.get("node", "")).strip()
    platform_ns = {ns.strip().lower() for ns in config.platform_namespaces}
    if namespace and namespace in platform_ns:
        return False
    if target_kind in DEFAULT_PLATFORM_KINDS:
        return False
    if reason in DEFAULT_PLATFORM_REASONS:
        return False
    if not namespace and (cluster or node):
        return False
    return True


def _parse_cluster_sample(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(item) for item in raw if item][:MAX_AFFECTED_CLUSTER_SAMPLE]
    try:
        parsed = json.loads(str(raw))
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if item][:MAX_AFFECTED_CLUSTER_SAMPLE]


def _encode_cluster_sample(clusters: Sequence[str]) -> str:
    return json.dumps(list(clusters)[:MAX_AFFECTED_CLUSTER_SAMPLE], separators=(",", ":"))


def _add_stat_delta(bucket: dict[str, int], decision: str, source: str) -> None:
    bucket[METRIC_TOTAL] = bucket.get(METRIC_TOTAL, 0) + 1
    d_key = f"{METRIC_DECISION_PREFIX}{decision}"
    s_key = f"{METRIC_SOURCE_PREFIX}{source}"
    bucket[d_key] = bucket.get(d_key, 0) + 1
    bucket[s_key] = bucket.get(s_key, 0) + 1


def resolve_sqlite_journal_mode() -> str:
    """Return the validated SQLite journal mode from SQLITE_JOURNAL_MODE (default WAL)."""
    raw = os.environ.get(SQLITE_JOURNAL_MODE_ENV, "").strip().upper()
    if raw in ALLOWED_SQLITE_JOURNAL_MODES:
        return raw
    return DEFAULT_SQLITE_JOURNAL_MODE


def _is_foldable_key(fold_key: str) -> bool:
    parts = fold_key.split(FOLD_KEY_SEPARATOR)
    return len(parts) >= 3 and bool(parts[0]) and bool(parts[2])


def _higher_severity(left: str, right: str) -> str:
    return left if SEVERITY_RANK.get(left, 0) >= SEVERITY_RANK.get(right, 0) else right


class StormController:
    """SQLite-backed storm controller safe across threads and CLI processes."""

    def __init__(
        self,
        state_dir: str | Path | None = None,
        config: StormConfig | None = None,
        db_path: str | Path | None = None,
    ) -> None:
        self.config = config or StormConfig()
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        self._pending_stats: dict[str, int] = {}
        self._pending_signal_count = 0
        self._last_stats_flush = time.monotonic()
        self._last_prune_mono: float | None = None
        self._last_prune_ts: float | None = None
        self._inserted_since_prune = 0
        if db_path is not None and str(db_path).strip() != "":
            target = Path(db_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            self.db_path: Path | None = target
            self._conn = self._open_connection(str(self.db_path), init_wal=True)
            self._init_schema(self._conn)
        elif state_dir is None or str(state_dir).strip() == "":
            self.db_path = None
            self._conn = self._open_connection(MEMORY_DB_URI, init_wal=False)
            self._init_schema(self._conn)
        else:
            directory = Path(state_dir)
            directory.mkdir(parents=True, exist_ok=True)
            self.db_path = directory / STATE_DB_FILENAME
            self._conn = self._open_connection(str(self.db_path), init_wal=True)
            self._init_schema(self._conn)

    def update_config(self, config: StormConfig) -> None:
        """Replace StormConfig atomically without closing the active SQLite connection."""
        with self._lock:
            self.config = config

    def close(self) -> None:
        """Flush buffered stats and close the persistent SQLite connection."""
        with self._lock:
            self._closed = True
            if self._conn is not None:
                try:
                    self._flush_stats_locked(self._conn, force=True)
                except sqlite3.Error:
                    pass
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    def _open_connection(self, target: str, *, init_wal: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(
            target,
            timeout=SQLITE_TIMEOUT_SECONDS,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        if init_wal and target != MEMORY_DB_URI:
            journal_mode = resolve_sqlite_journal_mode()
            conn.execute(f"PRAGMA journal_mode = {journal_mode}")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute(f"PRAGMA journal_size_limit = {SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
        return conn

    def _ensure_conn_locked(self) -> sqlite3.Connection:
        if self._closed:
            raise sqlite3.ProgrammingError("StormController connection is closed")
        if self._conn is None:
            if self.db_path is None:
                raise sqlite3.ProgrammingError("in-memory StormController connection is closed")
            self._conn = self._open_connection(str(self.db_path), init_wal=True)
            self._init_schema(self._conn)
        return self._conn

    def _reopen_conn_locked(self) -> sqlite3.Connection:
        if self._closed:
            raise sqlite3.ProgrammingError("StormController connection is closed")
        if self.db_path is None:
            raise sqlite3.OperationalError("cannot reopen closed in-memory StormController")
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None
        self._conn = self._open_connection(str(self.db_path), init_wal=True)
        self._init_schema(self._conn)
        return self._conn

    def _run_with_conn_locked(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        conn = self._ensure_conn_locked()
        try:
            return fn(conn)
        except (sqlite3.OperationalError, sqlite3.InterfaceError):
            if self.db_path is None:
                raise
            conn = self._reopen_conn_locked()
            return fn(conn)

    def _ensure_columns(
        self,
        conn: sqlite3.Connection,
        table: str,
        columns: tuple[tuple[str, str], ...],
    ) -> None:
        existing = {
            str(row["name"])
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for col_name, col_def in columns:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in TABLE_DDL_STATEMENTS:
                conn.execute(stmt)
            self._ensure_columns(conn, "episodes", EPISODES_MIGRATION_COLUMNS)
            self._ensure_columns(conn, "source_events", SOURCE_EVENTS_MIGRATION_COLUMNS)
            for stmt in INDEX_DDL_STATEMENTS:
                conn.execute(stmt)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def _should_flush_stats_locked(self, extra_count: int = 0) -> bool:
        total_count = self._pending_signal_count + extra_count
        if total_count <= 0 and not self._pending_stats:
            return False
        if total_count >= DEFAULT_STATS_FLUSH_COUNT:
            return True
        return (time.monotonic() - self._last_stats_flush) >= DEFAULT_STATS_FLUSH_INTERVAL_SECONDS

    def _write_stats_deltas(self, conn: sqlite3.Connection, deltas: dict[str, int]) -> None:
        if not deltas:
            return
        conn.executemany(
            "INSERT INTO stats (metric_key, metric_value) VALUES (?, ?) "
            "ON CONFLICT(metric_key) DO UPDATE SET metric_value = metric_value + excluded.metric_value",
            list(deltas.items()),
        )

    def _flush_stats_locked(self, conn: sqlite3.Connection, *, force: bool = False) -> None:
        if not self._pending_stats:
            self._pending_signal_count = 0
            return
        if not force and not self._should_flush_stats_locked():
            return
        deltas = dict(self._pending_stats)
        if conn.in_transaction:
            self._write_stats_deltas(conn, deltas)
        else:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._write_stats_deltas(conn, deltas)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        self._pending_stats.clear()
        self._pending_signal_count = 0
        self._last_stats_flush = time.monotonic()

    def _merge_pending_stats_locked(self, deltas: dict[str, int], count: int) -> None:
        for key, val in deltas.items():
            self._pending_stats[key] = self._pending_stats.get(key, 0) + val
        self._pending_signal_count += count

    def _prefilter(
        self, signal: dict[str, Any], platform_only: bool
    ) -> StormDecision | None:
        pr_filter = _pr_event_filter_reason(signal)
        if pr_filter is not None:
            return StormDecision(decision=DECISION_FILTERED, reason=pr_filter)
        if platform_only:
            keep, filter_reason = is_platform_signal(signal, self.config)
            if not keep:
                return StormDecision(decision=DECISION_FILTERED, reason=filter_reason)
        return None

    def peek_episodes(
        self, episode_keys: Sequence[str]
    ) -> dict[str, tuple[str, float]]:
        """Read (state, last_seen) for existing episode_keys without starting a write txn."""
        unique_keys = list(dict.fromkeys(str(k) for k in episode_keys if k))
        if not unique_keys:
            return {}
        with self._lock:
            def _op(conn: sqlite3.Connection) -> dict[str, tuple[str, float]]:
                found: dict[str, tuple[str, float]] = {}
                for start in range(0, len(unique_keys), _PEEK_CHUNK_SIZE):
                    chunk = unique_keys[start : start + _PEEK_CHUNK_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT episode_key, state, last_seen FROM episodes "
                        f"WHERE episode_key IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for row in rows:
                        found[str(row["episode_key"])] = (
                            str(row["state"]),
                            float(row["last_seen"]),
                        )
                return found

            return self._run_with_conn_locked(_op)

    def set_episode_session(self, episode_key: str, session_id: str) -> bool:
        """Persist session_id on an existing episode row."""
        key = str(episode_key or "").strip()
        sid = str(session_id or "").strip()
        if not key or not sid:
            return False
        with self._lock:
            def _op(conn: sqlite3.Connection) -> bool:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        "UPDATE episodes SET session_id = ? WHERE episode_key = ?",
                        (sid, key),
                    )
                    conn.execute("COMMIT")
                    return cur.rowcount > 0
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise

            return self._run_with_conn_locked(_op)

    def get_episode_session(self, episode_key: str) -> str:
        """Return the stored session_id for episode_key, or empty string if absent."""
        key = str(episode_key or "").strip()
        if not key:
            return ""
        with self._lock:
            def _op(conn: sqlite3.Connection) -> str:
                row = conn.execute(
                    "SELECT session_id FROM episodes WHERE episode_key = ?",
                    (key,),
                ).fetchone()
                return str(row["session_id"]) if row and row["session_id"] else ""

            return self._run_with_conn_locked(_op)

    def get_episode(self, episode_key: str) -> dict[str, Any] | None:
        """Return the episode row dict (with parsed affected_clusters), or None."""
        key = str(episode_key or "").strip()
        if not key:
            return None
        with self._lock:
            def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
                row = conn.execute(
                    "SELECT * FROM episodes WHERE episode_key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    return None
                data = dict(row)
                data["affected_clusters"] = _parse_cluster_sample(
                    data.get("affected_clusters_json")
                )
                return data

            return self._run_with_conn_locked(_op)

    def evaluate(
        self,
        signal: dict[str, Any],
        *,
        now: float | None = None,
        budget_per_hour: int | None = None,
        platform_only: bool | None = None,
    ) -> StormDecision:
        """Evaluate storm rules for signal and persist any state update."""
        return self.evaluate_batch(
            [signal],
            now=now,
            budget_per_hour=budget_per_hour,
            platform_only=platform_only,
        )[0]

    def evaluate_batch(
        self,
        signals: Sequence[dict[str, Any]],
        *,
        now: float | None = None,
        budget_per_hour: int | None = None,
        platform_only: bool | None = None,
    ) -> list[StormDecision]:
        """Evaluate a batch of signals inside a single BEGIN IMMEDIATE transaction.

        Filtered signals perform zero SQLite writes (stats are buffered in memory).
        """
        if not signals:
            return []
        ts = time.time() if now is None else float(now)
        effective_budget = (
            self.config.budget_per_hour if budget_per_hour is None else budget_per_hour
        )
        effective_platform_only = (
            self.config.platform_only if platform_only is None else platform_only
        )

        decisions: list[StormDecision | None] = [None] * len(signals)
        pending_indices: list[int] = []
        dedup_probe_indices: list[int] = []
        dedup_only_fallback: dict[int, StormDecision] = {}
        filtered_deltas: dict[str, int] = {}
        filtered_count = 0
        for idx, signal in enumerate(signals):
            filtered = self._prefilter(signal, effective_platform_only)
            if filtered is not None:
                decisions[idx] = filtered
                owner_src = str((signal.get("owner") or {}).get("source", OWNER_SOURCE_NONE)).strip()
                if (
                    effective_platform_only
                    and _pr_event_filter_reason(signal) is None
                    and str(signal.get("state", "")) != STATE_RESOLVED
                    and owner_src == OWNER_SOURCE_NONE
                    and is_platform_signal_needs_owner(signal, self.config)
                ):
                    dedup_probe_indices.append(idx)
                _add_stat_delta(filtered_deltas, filtered.decision, str(signal["source"]))
                filtered_count += 1
            else:
                pending_indices.append(idx)

        if dedup_probe_indices:
            existing_map = self.peek_episodes(
                [str(signals[idx]["episode_key"]) for idx in dedup_probe_indices]
            )
            dedup_win = self.config.dedup_window_seconds
            promoted = False
            for idx in dedup_probe_indices:
                sig = signals[idx]
                ex = existing_map.get(str(sig["episode_key"]))
                if ex is not None and ex[0] != STATE_RESOLVED and (ts - ex[1]) <= dedup_win:
                    prev = decisions[idx]
                    assert prev is not None
                    dedup_only_fallback[idx] = prev
                    decisions[idx] = None
                    src = str(sig["source"])
                    filtered_deltas[METRIC_TOTAL] -= 1
                    filtered_deltas[f"{METRIC_DECISION_PREFIX}{prev.decision}"] -= 1
                    filtered_deltas[f"{METRIC_SOURCE_PREFIX}{src}"] -= 1
                    filtered_count -= 1
                    pending_indices.append(idx)
                    promoted = True
            if promoted:
                pending_indices.sort()
                filtered_deltas = {k: v for k, v in filtered_deltas.items() if v}

        if not pending_indices:
            with self._lock:
                self._merge_pending_stats_locked(filtered_deltas, filtered_count)
            return [d for d in decisions if d is not None]

        with self._lock:
            def _op(conn: sqlite3.Connection) -> tuple[list[tuple[int, StormDecision]], dict[str, int], bool]:
                batch_results: list[tuple[int, StormDecision]] = []
                batch_deltas = dict(filtered_deltas)
                flushed = False
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for idx in pending_indices:
                        sig = signals[idx]
                        dec = self._evaluate_one_in_tx(
                            conn,
                            sig,
                            ts,
                            effective_budget,
                            dedup_only_fallback=dedup_only_fallback.get(idx),
                        )
                        batch_results.append((idx, dec))
                        _add_stat_delta(batch_deltas, dec.decision, str(sig["source"]))
                    self._maybe_prune_locked(conn, ts)
                    if self._should_flush_stats_locked(extra_count=len(signals)):
                        combined = dict(self._pending_stats)
                        for key, val in batch_deltas.items():
                            combined[key] = combined.get(key, 0) + val
                        self._write_stats_deltas(conn, combined)
                        flushed = True
                    conn.execute("COMMIT")
                    return batch_results, batch_deltas, flushed
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise

            batch_results, batch_deltas, flushed = self._run_with_conn_locked(_op)
            if flushed:
                self._pending_stats.clear()
                self._pending_signal_count = 0
                self._last_stats_flush = time.monotonic()
            else:
                self._merge_pending_stats_locked(batch_deltas, len(signals))

        for idx, dec in batch_results:
            decisions[idx] = dec

        # Propagate cross-cluster counts computed later in the same batch onto the
        # primary dispatched parent so callers see affected_cluster_count > 1 immediately.
        parent_updates: dict[str, StormDecision] = {}
        for dec in decisions:
            if (
                dec is not None
                and dec.decision == DECISION_FOLDED
                and dec.parent_episode_key
                and dec.affected_cluster_count > 1
            ):
                prev_upd = parent_updates.get(dec.parent_episode_key)
                if prev_upd is None or dec.affected_cluster_count >= prev_upd.affected_cluster_count:
                    parent_updates[dec.parent_episode_key] = dec
        if parent_updates:
            dispatched_parents: set[str] = set()
            for idx, (sig, dec) in enumerate(zip(signals, decisions)):
                if dec is None or dec.decision != DECISION_DISPATCH:
                    continue
                ep_key = str(sig["episode_key"])
                upd = parent_updates.get(ep_key)
                if upd is not None and upd.affected_cluster_count > dec.affected_cluster_count:
                    decisions[idx] = replace(
                        dec,
                        incident_key=upd.incident_key or dec.incident_key,
                        affected_cluster_count=upd.affected_cluster_count,
                        affected_clusters=upd.affected_clusters,
                    )
                    dispatched_parents.add(ep_key)
            if dispatched_parents:
                for idx, dec in enumerate(decisions):
                    if (
                        dec is not None
                        and dec.decision == DECISION_FOLDED
                        and dec.correlation_escalated
                        and dec.parent_episode_key in dispatched_parents
                    ):
                        decisions[idx] = replace(dec, correlation_escalated=False)

        return [d for d in decisions if d is not None]

    def _check_rate_limit(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: tuple[Any, ...],
        limit: int,
        ts: float,
    ) -> int | None:
        if limit <= 0:
            return None
        row = conn.execute(sql, params).fetchone()
        used = int(row["cnt"]) if row is not None else 0
        if used >= limit:
            oldest = float(row["oldest"]) if row["oldest"] is not None else ts
            return max(
                MIN_RETRY_AFTER_SECONDS,
                math.ceil((oldest + RATE_WINDOW_SECONDS) - ts),
            )
        return None

    def _try_cross_cluster_fold(
        self,
        conn: sqlite3.Connection,
        *,
        episode_key: str,
        signal_id: str,
        source: str,
        kind: str,
        adapter: str,
        state: str,
        severity: str,
        fold_key: str,
        title: str,
        cluster: str,
        incident_key: str,
        ts: float,
    ) -> StormDecision | None:
        threshold = self.config.cluster_correlation_threshold
        window = self.config.correlation_window_seconds
        if threshold <= 0 or window <= 0 or not cluster or not incident_key:
            return None
        corr_cutoff = ts - window
        candidates = conn.execute(
            "SELECT episode_key, severity, folded_count, affected_cluster_count, "
            "affected_clusters_json, cluster, first_seen FROM episodes "
            "WHERE incident_key = ? AND state = ? AND parent_episode_key = '' "
            "AND last_seen >= ? ORDER BY first_seen ASC LIMIT 20",
            (incident_key, STATE_FIRING, corr_cutoff),
        ).fetchall()
        parent = self._pick_fold_parent(candidates, episode_key, severity)
        if parent is None:
            return None
        parent_key = str(parent["episode_key"])
        parent_count = int(parent["affected_cluster_count"] or 0)
        parent_first_seen = float(parent["first_seen"])
        if parent_count >= threshold:
            sample = _parse_cluster_sample(parent["affected_clusters_json"])
            already_seen = cluster in sample or (
                conn.execute(
                    "SELECT 1 FROM episodes WHERE incident_key = ? AND cluster = ? "
                    "AND first_seen >= ? LIMIT 1",
                    (incident_key, cluster, parent_first_seen),
                ).fetchone()
                is not None
            )
            new_affected = parent_count if already_seen else parent_count + 1
            if not already_seen and len(sample) < MAX_AFFECTED_CLUSTER_SAMPLE:
                sample.append(cluster)
        else:
            distinct_rows = conn.execute(
                "SELECT DISTINCT cluster FROM episodes "
                "WHERE incident_key = ? AND state = ? AND last_seen >= ? AND cluster != '' "
                "LIMIT ?",
                (incident_key, STATE_FIRING, corr_cutoff, MAX_AFFECTED_CLUSTER_SAMPLE),
            ).fetchall()
            distinct_list = [str(r["cluster"]) for r in distinct_rows]
            distinct_set = set(distinct_list)
            distinct_set.add(cluster)
            if len(distinct_set) < threshold:
                return None
            if len(distinct_rows) >= MAX_AFFECTED_CLUSTER_SAMPLE:
                cnt_row = conn.execute(
                    "SELECT COUNT(DISTINCT cluster) AS cnt FROM episodes "
                    "WHERE incident_key = ? AND state = ? AND last_seen >= ? AND cluster != ''",
                    (incident_key, STATE_FIRING, corr_cutoff),
                ).fetchone()
                base_cnt = int(cnt_row["cnt"]) if cnt_row else len(distinct_rows)
                has_cluster = conn.execute(
                    "SELECT 1 FROM episodes WHERE incident_key = ? AND state = ? "
                    "AND last_seen >= ? AND cluster = ? LIMIT 1",
                    (incident_key, STATE_FIRING, corr_cutoff, cluster),
                ).fetchone()
                new_affected = base_cnt if has_cluster is not None else base_cnt + 1
            else:
                new_affected = len(distinct_set)
            sample = list(distinct_list[:MAX_AFFECTED_CLUSTER_SAMPLE])
            if cluster not in sample and len(sample) < MAX_AFFECTED_CLUSTER_SAMPLE:
                sample.append(cluster)

        parent_folded = int(parent["folded_count"] or 0)
        max_folded = int(self.config.max_folded_per_parent)
        at_cap = max_folded > 0 and parent_folded >= max_folded
        if at_cap and len(sample) >= MAX_AFFECTED_CLUSTER_SAMPLE and new_affected > parent_count:
            # Avoid double-counting unrecorded clusters once child row storage is capped.
            new_affected = parent_count
        escalated = (parent_count < threshold <= new_affected) or (
            new_affected > parent_count and new_affected in CORRELATION_ESCALATION_MILESTONES
        )
        if at_cap:
            if new_affected > parent_count:
                conn.execute(
                    "UPDATE episodes SET affected_cluster_count = ?, affected_clusters_json = ? "
                    "WHERE episode_key = ?",
                    (new_affected, _encode_cluster_sample(sample), parent_key),
                )
            return StormDecision(
                decision=DECISION_FOLDED,
                reason=(
                    f"folded into multi-cluster incident {incident_key} "
                    f"({parent_key}, {new_affected} clusters, child cap reached)"
                ),
                parent_episode_key=parent_key,
                incident_key=incident_key,
                affected_cluster_count=new_affected,
                affected_clusters=tuple(sample),
                correlation_escalated=escalated,
            )

        conn.execute(
            "UPDATE episodes SET folded_count = folded_count + 1, last_seen = ?, "
            "affected_cluster_count = ?, affected_clusters_json = ? "
            "WHERE episode_key = ?",
            (ts, new_affected, _encode_cluster_sample(sample), parent_key),
        )
        self._upsert_episode(
            conn,
            episode_key=episode_key,
            signal_id=signal_id,
            source=source,
            kind=kind,
            adapter=adapter,
            state=state,
            severity=severity,
            fold_key=fold_key,
            parent_episode_key=parent_key,
            title=title,
            first_seen=ts,
            last_seen=ts,
            resolved_at=None,
            count=1,
            folded_count=0,
            cluster=cluster,
            incident_key=incident_key,
            affected_clusters_json=_encode_cluster_sample([cluster]),
            affected_cluster_count=1,
            session_id="",
        )
        return StormDecision(
            decision=DECISION_FOLDED,
            reason=(
                f"folded into multi-cluster incident {incident_key} "
                f"({parent_key}, {new_affected} clusters)"
            ),
            parent_episode_key=parent_key,
            incident_key=incident_key,
            affected_cluster_count=new_affected,
            affected_clusters=tuple(sample),
            correlation_escalated=escalated,
        )

    def _evaluate_one_in_tx(
        self,
        conn: sqlite3.Connection,
        signal: dict[str, Any],
        ts: float,
        budget_per_hour: int,
        *,
        dedup_only_fallback: StormDecision | None = None,
    ) -> StormDecision:
        episode_key = str(signal["episode_key"])
        signal_id = str(signal["signal_id"])
        source = str(signal["source"])
        kind = str(signal["kind"])
        adapter = str(signal["adapter"])
        state = str(signal["state"])
        severity = str(signal.get("severity", SEVERITY_UNKNOWN))
        fold_key = str(signal.get("fold_key", ""))
        title = str(signal.get("title", ""))
        target = signal.get("target") or {}
        cluster = str(target.get("cluster", "")).strip()
        reason_text = str(signal.get("reason", "")).strip()
        incident_key = (
            compute_incident_key(source, kind, target, reason_text)
            if reason_text
            else ""
        )

        existing = conn.execute(
            "SELECT * FROM episodes WHERE episode_key = ?",
            (episode_key,),
        ).fetchone()

        if state == STATE_RESOLVED:
            return self._handle_resolved(conn, existing, signal, ts)

        if (
            existing is not None
            and existing["state"] != STATE_RESOLVED
            and (ts - float(existing["last_seen"])) <= self.config.dedup_window_seconds
        ):
            new_count = int(existing["count"]) + 1
            merged_sev = _higher_severity(severity, str(existing["severity"]))
            if state == STATE_FIRING and existing["resolved_at"] is not None:
                conn.execute(
                    "UPDATE episodes SET last_seen = ?, count = ?, severity = ?, signal_id = ?, "
                    "resolved_at = NULL WHERE episode_key = ?",
                    (ts, new_count, merged_sev, signal_id, episode_key),
                )
            else:
                conn.execute(
                    "UPDATE episodes SET last_seen = ?, count = ?, severity = ?, signal_id = ? "
                    "WHERE episode_key = ?",
                    (ts, new_count, merged_sev, signal_id, episode_key),
                )
            return StormDecision(
                decision=DECISION_DEDUPED,
                reason="duplicate episode within dedup window",
                parent_episode_key=str(existing["parent_episode_key"]) or episode_key,
                occurrence_count=new_count,
                incident_key=str(existing["incident_key"] or incident_key),
            )

        if dedup_only_fallback is not None:
            return dedup_only_fallback

        if state == STATE_FIRING and _is_foldable_key(fold_key):
            fold_cutoff = ts - self.config.fold_window_seconds
            candidates = conn.execute(
                "SELECT episode_key, severity, folded_count FROM episodes "
                "WHERE fold_key = ? AND state = ? AND parent_episode_key = '' "
                "AND last_seen >= ? ORDER BY first_seen ASC",
                (fold_key, STATE_FIRING, fold_cutoff),
            ).fetchall()
            parent = self._pick_fold_parent(candidates, episode_key, severity)
            if parent is not None:
                parent_key = str(parent["episode_key"])
                parent_folded = int(parent["folded_count"] or 0)
                max_folded = int(self.config.max_folded_per_parent)
                if max_folded > 0 and parent_folded >= max_folded:
                    return StormDecision(
                        decision=DECISION_FOLDED,
                        reason=f"folded into active episode {parent_key} (child cap reached)",
                        parent_episode_key=parent_key,
                        incident_key=incident_key,
                    )
                conn.execute(
                    "UPDATE episodes SET folded_count = folded_count + 1, last_seen = ? "
                    "WHERE episode_key = ?",
                    (ts, parent_key),
                )
                self._upsert_episode(
                    conn,
                    episode_key=episode_key,
                    signal_id=signal_id,
                    source=source,
                    kind=kind,
                    adapter=adapter,
                    state=state,
                    severity=severity,
                    fold_key=fold_key,
                    parent_episode_key=parent_key,
                    title=title,
                    first_seen=ts,
                    last_seen=ts,
                    resolved_at=None,
                    count=1,
                    folded_count=0,
                    cluster=cluster,
                    incident_key=incident_key,
                    affected_clusters_json=_encode_cluster_sample([cluster] if cluster else []),
                    affected_cluster_count=1 if cluster else 0,
                    session_id="",
                )
                return StormDecision(
                    decision=DECISION_FOLDED,
                    reason=f"folded into active episode {parent_key}",
                    parent_episode_key=parent_key,
                    incident_key=incident_key,
                )

        if state == STATE_FIRING and incident_key and cluster:
            correlated = self._try_cross_cluster_fold(
                conn,
                episode_key=episode_key,
                signal_id=signal_id,
                source=source,
                kind=kind,
                adapter=adapter,
                state=state,
                severity=severity,
                fold_key=fold_key,
                title=title,
                cluster=cluster,
                incident_key=incident_key,
                ts=ts,
            )
            if correlated is not None:
                return correlated

        per_cluster_limit = self.config.per_cluster_budget_per_hour
        fleet_limit = self.config.fleet_budget_per_hour
        if budget_per_hour > 0 or (per_cluster_limit > 0 and cluster) or fleet_limit > 0:
            window_start = ts - RATE_WINDOW_SECONDS
            retry_after = self._check_rate_limit(
                conn,
                "SELECT COUNT(*) AS cnt, MIN(ts) AS oldest FROM source_events "
                "WHERE source = ? AND ts > ?",
                (source, window_start),
                budget_per_hour,
                ts,
            )
            if retry_after is not None:
                return StormDecision(
                    decision=DECISION_RATE_LIMITED,
                    reason=f"source {source!r} reached hourly budget ({budget_per_hour})",
                    retry_after_seconds=retry_after,
                    incident_key=incident_key,
                )
            if per_cluster_limit > 0 and cluster:
                retry_after = self._check_rate_limit(
                    conn,
                    "SELECT COUNT(*) AS cnt, MIN(ts) AS oldest FROM source_events "
                    "WHERE source = ? AND cluster = ? AND ts > ?",
                    (source, cluster, window_start),
                    per_cluster_limit,
                    ts,
                )
                if retry_after is not None:
                    return StormDecision(
                        decision=DECISION_RATE_LIMITED,
                        reason=(
                            f"cluster {cluster!r} on source {source!r} reached hourly budget "
                            f"({per_cluster_limit})"
                        ),
                        retry_after_seconds=retry_after,
                        incident_key=incident_key,
                    )
            if fleet_limit > 0:
                retry_after = self._check_rate_limit(
                    conn,
                    "SELECT COUNT(*) AS cnt, MIN(ts) AS oldest FROM source_events "
                    "WHERE ts > ?",
                    (window_start,),
                    fleet_limit,
                    ts,
                )
                if retry_after is not None:
                    return StormDecision(
                        decision=DECISION_RATE_LIMITED,
                        reason=f"fleet reached hourly budget ({fleet_limit})",
                        retry_after_seconds=retry_after,
                        incident_key=incident_key,
                    )
            conn.execute(
                "INSERT INTO source_events (source, cluster, ts) VALUES (?, ?, ?)",
                (source, cluster, ts),
            )

        initial_clusters = [cluster] if cluster else []
        self._upsert_episode(
            conn,
            episode_key=episode_key,
            signal_id=signal_id,
            source=source,
            kind=kind,
            adapter=adapter,
            state=state,
            severity=severity,
            fold_key=fold_key,
            parent_episode_key="",
            title=title,
            first_seen=ts,
            last_seen=ts,
            resolved_at=None,
            count=1,
            folded_count=0,
            cluster=cluster,
            incident_key=incident_key,
            affected_clusters_json=_encode_cluster_sample(initial_clusters),
            affected_cluster_count=len(initial_clusters),
            session_id="",
        )
        return StormDecision(
            decision=DECISION_DISPATCH,
            reason="new episode",
            incident_key=incident_key,
            affected_cluster_count=len(initial_clusters),
            affected_clusters=tuple(initial_clusters),
        )

    def _pick_fold_parent(
        self,
        candidates: list[sqlite3.Row],
        episode_key: str,
        severity: str,
    ) -> sqlite3.Row | None:
        is_critical = severity == SEVERITY_CRITICAL
        for row in candidates:
            if str(row["episode_key"]) == episode_key:
                continue
            parent_sev = str(row["severity"])
            if is_critical and parent_sev != SEVERITY_CRITICAL:
                continue
            return row
        return None

    def _check_resolved_budget(
        self,
        conn: sqlite3.Connection,
        source: str,
        ts: float,
    ) -> tuple[int | None, str]:
        res_limit = self.config.resolved_budget_per_hour
        fleet_res_limit = self.config.fleet_resolved_budget_per_hour
        if res_limit <= 0 and fleet_res_limit <= 0:
            return None, ""
        window_start = ts - RATE_WINDOW_SECONDS
        if res_limit > 0:
            retry_after = self._check_rate_limit(
                conn,
                "SELECT COUNT(*) AS cnt, MIN(ts) AS oldest FROM resolved_events "
                "WHERE source = ? AND ts > ?",
                (source, window_start),
                res_limit,
                ts,
            )
            if retry_after is not None:
                return retry_after, f"source {source!r} reached resolved hourly budget ({res_limit})"
        if fleet_res_limit > 0:
            retry_after = self._check_rate_limit(
                conn,
                "SELECT COUNT(*) AS cnt, MIN(ts) AS oldest FROM resolved_events "
                "WHERE ts > ?",
                (window_start,),
                fleet_res_limit,
                ts,
            )
            if retry_after is not None:
                return retry_after, f"fleet reached resolved hourly budget ({fleet_res_limit})"
        return None, ""

    def _record_resolved_budget(self, conn: sqlite3.Connection, source: str, ts: float) -> None:
        if self.config.resolved_budget_per_hour > 0 or self.config.fleet_resolved_budget_per_hour > 0:
            conn.execute(
                "INSERT INTO resolved_events (source, ts) VALUES (?, ?)",
                (source, ts),
            )

    def _handle_resolved(
        self,
        conn: sqlite3.Connection,
        existing: sqlite3.Row | None,
        signal: dict[str, Any],
        ts: float,
    ) -> StormDecision:
        episode_key = str(signal["episode_key"])
        source = str(signal["source"])
        if existing is None:
            return StormDecision(
                decision=DECISION_DEDUPED,
                reason="resolved signal with no active episode",
            )
        parent_key = str(existing["parent_episode_key"] or "")
        if existing["state"] == STATE_RESOLVED:
            return StormDecision(
                decision=DECISION_DEDUPED,
                reason="episode already resolved",
                parent_episode_key=parent_key or episode_key,
                occurrence_count=int(existing["count"]),
            )
        if (ts - float(existing["last_seen"])) > self.config.resolved_window_seconds:
            return StormDecision(
                decision=DECISION_DEDUPED,
                reason="episode outside resolved update window",
            )
        new_count = int(existing["count"]) + 1
        if parent_key != "":
            parent = conn.execute(
                "SELECT * FROM episodes WHERE episode_key = ?",
                (parent_key,),
            ).fetchone()
            rem_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM episodes "
                "WHERE parent_episode_key = ? AND state = ? AND episode_key != ?",
                (parent_key, STATE_FIRING, episode_key),
            ).fetchone()
            remaining_other = int(rem_row["cnt"]) if rem_row else 0
            completes_parent = (
                parent is not None
                and parent["resolved_at"] is not None
                and str(parent["state"]) != STATE_RESOLVED
                and remaining_other == 0
            )
            if completes_parent:
                assert parent is not None
                parent_kind = str(parent["kind"] or "").strip().lower()
                parent_source = str(parent["source"] or source)
                p_incident_key = str(parent["incident_key"] or "")
                p_affected_count = int(parent["affected_cluster_count"] or 0)
                p_affected_clusters = tuple(_parse_cluster_sample(parent["affected_clusters_json"]))
                if parent_kind != KIND_PR_EVENT:
                    retry_after, limit_reason = self._check_resolved_budget(conn, parent_source, ts)
                    if retry_after is not None:
                        return StormDecision(
                            decision=DECISION_RATE_LIMITED,
                            reason=limit_reason,
                            parent_episode_key=parent_key,
                            retry_after_seconds=retry_after,
                            occurrence_count=new_count,
                            incident_key=p_incident_key,
                            affected_cluster_count=p_affected_count,
                            affected_clusters=p_affected_clusters,
                        )
                    self._record_resolved_budget(conn, parent_source, ts)
                conn.execute(
                    "UPDATE episodes SET state = ?, resolved_at = ?, last_seen = ?, count = ? "
                    "WHERE episode_key = ?",
                    (STATE_RESOLVED, ts, ts, new_count, episode_key),
                )
                conn.execute(
                    "UPDATE episodes SET state = ?, resolved_at = ?, last_seen = ?, "
                    "folded_count = MAX(0, folded_count - 1) WHERE episode_key = ?",
                    (STATE_RESOLVED, ts, ts, parent_key),
                )
                if parent_kind == KIND_PR_EVENT:
                    return StormDecision(
                        decision=DECISION_FILTERED,
                        reason="pr-event closed without dispatch",
                        parent_episode_key=parent_key,
                        occurrence_count=new_count,
                    )
                return StormDecision(
                    decision=DECISION_RESOLVED_UPDATE,
                    reason="resolved active episode after final folded child resolved",
                    parent_episode_key=parent_key,
                    occurrence_count=new_count,
                    incident_key=p_incident_key,
                    affected_cluster_count=p_affected_count,
                    affected_clusters=p_affected_clusters,
                )

            conn.execute(
                "UPDATE episodes SET state = ?, resolved_at = ?, last_seen = ?, count = ? "
                "WHERE episode_key = ?",
                (STATE_RESOLVED, ts, ts, new_count, episode_key),
            )
            conn.execute(
                "UPDATE episodes SET folded_count = MAX(0, folded_count - 1), last_seen = ? "
                "WHERE episode_key = ?",
                (ts, parent_key),
            )
            return StormDecision(
                decision=DECISION_DEDUPED,
                reason=f"folded child episode resolved (parent {parent_key})",
                parent_episode_key=parent_key,
                occurrence_count=new_count,
                incident_key=str(existing["incident_key"] or ""),
            )

        ep_kind = str(existing["kind"] or signal.get("kind") or "").strip().lower()
        if ep_kind == KIND_PR_EVENT:
            conn.execute(
                "UPDATE episodes SET state = ?, resolved_at = ?, last_seen = ?, count = ? "
                "WHERE episode_key = ?",
                (STATE_RESOLVED, ts, ts, new_count, episode_key),
            )
            return StormDecision(
                decision=DECISION_FILTERED,
                reason="pr-event closed without dispatch",
                parent_episode_key=episode_key,
                occurrence_count=new_count,
            )

        incident_key = str(existing["incident_key"] or "")
        affected_count = int(existing["affected_cluster_count"] or 0)
        affected_clusters = tuple(_parse_cluster_sample(existing["affected_clusters_json"]))
        active_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM episodes WHERE parent_episode_key = ? AND state = ?",
            (episode_key, STATE_FIRING),
        ).fetchone()
        active_children = int(active_row["cnt"]) if active_row else 0
        if active_children > 0:
            # Keep state='firing' with resolved_at populated until the last
            # folded child resolves, avoiding an extra column on episodes.
            conn.execute(
                "UPDATE episodes SET resolved_at = COALESCE(resolved_at, ?), "
                "last_seen = ?, count = ? WHERE episode_key = ?",
                (ts, ts, new_count, episode_key),
            )
            return StormDecision(
                decision=DECISION_DEDUPED,
                reason=f"parent resolved while {active_children} folded child episode(s) still firing",
                parent_episode_key=episode_key,
                occurrence_count=new_count,
                incident_key=incident_key,
                affected_cluster_count=affected_count,
                affected_clusters=affected_clusters,
            )

        retry_after, limit_reason = self._check_resolved_budget(conn, source, ts)
        if retry_after is not None:
            return StormDecision(
                decision=DECISION_RATE_LIMITED,
                reason=limit_reason,
                parent_episode_key=episode_key,
                retry_after_seconds=retry_after,
                occurrence_count=new_count,
                incident_key=incident_key,
                affected_cluster_count=affected_count,
                affected_clusters=affected_clusters,
            )
        self._record_resolved_budget(conn, source, ts)
        conn.execute(
            "UPDATE episodes SET state = ?, resolved_at = ?, last_seen = ?, count = ? "
            "WHERE episode_key = ?",
            (STATE_RESOLVED, ts, ts, new_count, episode_key),
        )
        return StormDecision(
            decision=DECISION_RESOLVED_UPDATE,
            reason="resolved active episode",
            parent_episode_key=episode_key,
            occurrence_count=new_count,
            incident_key=incident_key,
            affected_cluster_count=affected_count,
            affected_clusters=affected_clusters,
        )

    def _upsert_episode(
        self,
        conn: sqlite3.Connection,
        *,
        episode_key: str,
        signal_id: str,
        source: str,
        kind: str,
        adapter: str,
        state: str,
        severity: str,
        fold_key: str,
        parent_episode_key: str,
        title: str,
        first_seen: float,
        last_seen: float,
        resolved_at: float | None,
        count: int,
        folded_count: int,
        cluster: str = "",
        incident_key: str = "",
        affected_clusters_json: str = "[]",
        affected_cluster_count: int = 0,
        session_id: str = "",
    ) -> None:
        conn.execute(
            """
            INSERT INTO episodes (
                episode_key, signal_id, source, kind, adapter, state, severity,
                fold_key, parent_episode_key, title, first_seen, last_seen,
                resolved_at, count, folded_count, cluster, incident_key,
                affected_clusters_json, affected_cluster_count, session_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(episode_key) DO UPDATE SET
                signal_id = excluded.signal_id,
                state = excluded.state,
                severity = excluded.severity,
                fold_key = excluded.fold_key,
                parent_episode_key = excluded.parent_episode_key,
                title = excluded.title,
                first_seen = excluded.first_seen,
                last_seen = excluded.last_seen,
                resolved_at = excluded.resolved_at,
                count = excluded.count,
                folded_count = excluded.folded_count,
                cluster = excluded.cluster,
                incident_key = excluded.incident_key,
                affected_clusters_json = excluded.affected_clusters_json,
                affected_cluster_count = excluded.affected_cluster_count,
                session_id = excluded.session_id
            """,
            (
                episode_key,
                signal_id,
                source,
                kind,
                adapter,
                state,
                severity,
                fold_key,
                parent_episode_key,
                title,
                first_seen,
                last_seen,
                resolved_at,
                count,
                folded_count,
                cluster,
                incident_key,
                affected_clusters_json,
                affected_cluster_count,
                session_id,
            ),
        )
        self._inserted_since_prune += 1

    def _maybe_prune_locked(self, conn: sqlite3.Connection, ts: float) -> None:
        interval = max(0, int(self.config.prune_interval_seconds))
        mono_now = time.monotonic()
        cap_trigger = 0
        if self.config.max_episodes > 0:
            cap_trigger = max(
                1,
                min(int(self.config.prune_batch_limit or 1), max(1, self.config.max_episodes // 4)),
            )
        due_by_inserts = cap_trigger > 0 and self._inserted_since_prune >= cap_trigger
        due_by_time = (
            interval <= 0
            or self._last_prune_mono is None
            or (mono_now - self._last_prune_mono) >= interval
            or (self._last_prune_ts is not None and (ts - self._last_prune_ts) >= interval)
        )
        if not due_by_time and not due_by_inserts:
            return
        self._inserted_since_prune = 0
        if due_by_time:
            self._last_prune_mono = mono_now
            self._last_prune_ts = ts
            self._prune_old_episodes(conn, ts)
            self._prune_rate_events(conn, ts)
        else:
            self._enforce_max_episodes(conn)

    def _prune_rate_events(self, conn: sqlite3.Connection, ts: float) -> None:
        window_start = ts - RATE_WINDOW_SECONDS
        conn.execute(
            "DELETE FROM source_events WHERE rowid IN ("
            "SELECT rowid FROM source_events WHERE ts <= ? LIMIT ?"
            ")",
            (window_start, DEFAULT_RATE_PRUNE_BATCH_LIMIT),
        )
        conn.execute(
            "DELETE FROM resolved_events WHERE rowid IN ("
            "SELECT rowid FROM resolved_events WHERE ts <= ? LIMIT ?"
            ")",
            (window_start, DEFAULT_RATE_PRUNE_BATCH_LIMIT),
        )

    def _prune_old_episodes(self, conn: sqlite3.Connection, ts: float) -> None:
        batch_limit = max(1, int(self.config.prune_batch_limit))
        if self.config.retention_seconds > 0:
            conn.execute(
                "DELETE FROM episodes WHERE rowid IN ("
                "SELECT rowid FROM episodes WHERE state = ? AND last_seen < ? LIMIT ?"
                ")",
                (STATE_RESOLVED, ts - self.config.retention_seconds, batch_limit),
            )
        if self.config.stale_firing_retention_seconds > 0:
            conn.execute(
                "DELETE FROM episodes WHERE rowid IN ("
                "SELECT rowid FROM episodes WHERE state = ? AND last_seen < ? LIMIT ?"
                ")",
                (STATE_FIRING, ts - self.config.stale_firing_retention_seconds, batch_limit),
            )
        if self.config.info_retention_seconds > 0:
            conn.execute(
                "DELETE FROM episodes WHERE rowid IN ("
                "SELECT rowid FROM episodes WHERE state = ? AND last_seen < ? LIMIT ?"
                ")",
                (STATE_INFO, ts - self.config.info_retention_seconds, batch_limit),
            )
        if self.config.max_episodes > 0:
            self._enforce_max_episodes(conn)

    def _enforce_max_episodes(self, conn: sqlite3.Connection) -> None:
        if self.config.max_episodes <= 0:
            return
        total_row = conn.execute("SELECT COUNT(*) AS cnt FROM episodes").fetchone()
        total_cnt = int(total_row["cnt"]) if total_row else 0
        excess = total_cnt - self.config.max_episodes
        if excess <= 0:
            return
        tiers: tuple[tuple[str, tuple[Any, ...]], ...] = (
            (
                "DELETE FROM episodes WHERE rowid IN ("
                "SELECT rowid FROM episodes WHERE state = ? ORDER BY last_seen ASC LIMIT ?"
                ")",
                (STATE_RESOLVED,),
            ),
            (
                "DELETE FROM episodes WHERE rowid IN ("
                "SELECT rowid FROM episodes WHERE state = ? ORDER BY last_seen ASC LIMIT ?"
                ")",
                (STATE_INFO,),
            ),
            (
                "DELETE FROM episodes WHERE rowid IN ("
                "SELECT rowid FROM episodes WHERE parent_episode_key != '' ORDER BY last_seen ASC LIMIT ?"
                ")",
                (),
            ),
            (
                "DELETE FROM episodes WHERE rowid IN ("
                "SELECT rowid FROM episodes ORDER BY last_seen ASC LIMIT ?"
                ")",
                (),
            ),
        )
        for sql, prefix_params in tiers:
            if excess <= 0:
                break
            cur = conn.execute(sql, (*prefix_params, excess))
            if cur.rowcount and cur.rowcount > 0:
                excess -= cur.rowcount

    def stats(self) -> dict[str, Any]:
        """Flush buffered counters and return aggregate storm-control and episode counts."""
        with self._lock:
            def _op(conn: sqlite3.Connection) -> dict[str, Any]:
                self._flush_stats_locked(conn, force=True)
                return self._stats_locked(conn)

            return self._run_with_conn_locked(_op)

    def _stats_locked(self, conn: sqlite3.Connection) -> dict[str, Any]:
        decisions: dict[str, int] = {}
        sources: dict[str, int] = {}
        total = 0
        for row in conn.execute("SELECT metric_key, metric_value FROM stats").fetchall():
            key = str(row["metric_key"])
            val = int(row["metric_value"])
            if key == METRIC_TOTAL:
                total = val
            elif key.startswith(METRIC_DECISION_PREFIX):
                decisions[key[len(METRIC_DECISION_PREFIX) :]] = val
            elif key.startswith(METRIC_SOURCE_PREFIX):
                sources[key[len(METRIC_SOURCE_PREFIX) :]] = val
        active_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM episodes WHERE state = ?",
            (STATE_FIRING,),
        ).fetchone()
        resolved_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM episodes WHERE state = ?",
            (STATE_RESOLVED,),
        ).fetchone()
        return {
            "total": total,
            "decisions": decisions,
            "sources": sources,
            "active_episodes": int(active_row["cnt"]) if active_row else 0,
            "resolved_episodes": int(resolved_row["cnt"]) if resolved_row else 0,
        }
