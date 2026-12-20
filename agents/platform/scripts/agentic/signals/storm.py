"""Persisted storm control: dedup, folding, resolved updates, budgets, platform filter."""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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
)

STATE_DB_FILENAME = "storm_state.db"
MEMORY_DB_URI = ":memory:"
SQLITE_TIMEOUT_SECONDS = 10.0
SQLITE_BUSY_TIMEOUT_MS = 10000

DEFAULT_DEDUP_WINDOW_SECONDS = 1800
DEFAULT_FOLD_WINDOW_SECONDS = 900
DEFAULT_RESOLVED_WINDOW_SECONDS = 86400
DEFAULT_BUDGET_PER_HOUR = 60
DEFAULT_RETENTION_SECONDS = 604800
RATE_WINDOW_SECONDS = 3600
MIN_RETRY_AFTER_SECONDS = 1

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

DDL_STATEMENTS = (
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
        folded_count INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_episodes_fold_state
    ON episodes (fold_key, state, parent_episode_key, last_seen)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_episodes_state_last_seen
    ON episodes (state, last_seen)
    """,
    """
    CREATE TABLE IF NOT EXISTS source_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        ts REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_source_events_source_ts
    ON source_events (source, ts)
    """,
    """
    CREATE TABLE IF NOT EXISTS stats (
        metric_key TEXT PRIMARY KEY,
        metric_value INTEGER NOT NULL
    )
    """,
)


@dataclass(frozen=True)
class StormConfig:
    """Policy parameters governing storm control and noise filtering."""

    dedup_window_seconds: int = DEFAULT_DEDUP_WINDOW_SECONDS
    fold_window_seconds: int = DEFAULT_FOLD_WINDOW_SECONDS
    resolved_window_seconds: int = DEFAULT_RESOLVED_WINDOW_SECONDS
    budget_per_hour: int = DEFAULT_BUDGET_PER_HOUR
    retention_seconds: int = DEFAULT_RETENTION_SECONDS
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
        if not head_repo or not repo or head_repo == repo:
            return "self-authored pr-event branch"
    return None


def _is_foldable_key(fold_key: str) -> bool:
    parts = fold_key.split(FOLD_KEY_SEPARATOR)
    return bool(parts and parts[0])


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
        self._memory_conn: sqlite3.Connection | None = None
        if db_path is not None and str(db_path).strip() != "":
            target = Path(db_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            self.db_path = target
            conn = self._open_connection(str(self.db_path))
            try:
                self._init_schema(conn)
            finally:
                conn.close()
        elif state_dir is None or str(state_dir).strip() == "":
            self.db_path = None
            self._memory_conn = self._open_connection(MEMORY_DB_URI)
            self._init_schema(self._memory_conn)
        else:
            directory = Path(state_dir)
            directory.mkdir(parents=True, exist_ok=True)
            self.db_path = directory / STATE_DB_FILENAME
            conn = self._open_connection(str(self.db_path))
            try:
                self._init_schema(conn)
            finally:
                conn.close()

    def close(self) -> None:
        """Close the in-memory SQLite handle if one is open."""
        with self._lock:
            if self._memory_conn is not None:
                self._memory_conn.close()
                self._memory_conn = None

    def _open_connection(self, target: str) -> sqlite3.Connection:
        conn = sqlite3.connect(
            target,
            timeout=SQLITE_TIMEOUT_SECONDS,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        if target != MEMORY_DB_URI:
            conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in DDL_STATEMENTS:
                conn.execute(stmt)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def _increment_stat(self, conn: sqlite3.Connection, key: str) -> None:
        conn.execute(
            "INSERT INTO stats (metric_key, metric_value) VALUES (?, 1) "
            "ON CONFLICT(metric_key) DO UPDATE SET metric_value = metric_value + 1",
            (key,),
        )

    def _record_decision_stats(
        self, conn: sqlite3.Connection, decision: str, source: str
    ) -> None:
        self._increment_stat(conn, METRIC_TOTAL)
        self._increment_stat(conn, f"{METRIC_DECISION_PREFIX}{decision}")
        self._increment_stat(conn, f"{METRIC_SOURCE_PREFIX}{source}")

    def evaluate(
        self,
        signal: dict[str, Any],
        *,
        now: float | None = None,
        budget_per_hour: int | None = None,
        platform_only: bool | None = None,
    ) -> StormDecision:
        """Evaluate storm rules for signal and persist any state update."""
        ts = time.time() if now is None else float(now)
        effective_budget = (
            self.config.budget_per_hour if budget_per_hour is None else budget_per_hour
        )
        effective_platform_only = (
            self.config.platform_only if platform_only is None else platform_only
        )
        with self._lock:
            if self._memory_conn is not None:
                return self._evaluate_locked(
                    self._memory_conn,
                    signal,
                    ts,
                    effective_budget,
                    effective_platform_only,
                )
            assert self.db_path is not None
            conn = self._open_connection(str(self.db_path))
            try:
                return self._evaluate_locked(
                    conn, signal, ts, effective_budget, effective_platform_only
                )
            finally:
                conn.close()

    def _evaluate_locked(
        self,
        conn: sqlite3.Connection,
        signal: dict[str, Any],
        ts: float,
        budget_per_hour: int,
        platform_only: bool,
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

        conn.execute("BEGIN IMMEDIATE")
        try:
            pr_filter = _pr_event_filter_reason(signal)
            if pr_filter is not None:
                self._record_decision_stats(conn, DECISION_FILTERED, source)
                conn.execute("COMMIT")
                return StormDecision(decision=DECISION_FILTERED, reason=pr_filter)

            if platform_only:
                keep, filter_reason = is_platform_signal(signal, self.config)
                if not keep:
                    self._record_decision_stats(conn, DECISION_FILTERED, source)
                    conn.execute("COMMIT")
                    return StormDecision(decision=DECISION_FILTERED, reason=filter_reason)

            existing = conn.execute(
                "SELECT * FROM episodes WHERE episode_key = ?",
                (episode_key,),
            ).fetchone()

            if state == STATE_RESOLVED:
                decision = self._handle_resolved(conn, existing, signal, ts)
                self._record_decision_stats(conn, decision.decision, source)
                conn.execute("COMMIT")
                return decision

            if (
                existing is not None
                and existing["state"] != STATE_RESOLVED
                and (ts - float(existing["last_seen"])) <= self.config.dedup_window_seconds
            ):
                new_count = int(existing["count"]) + 1
                merged_sev = _higher_severity(severity, str(existing["severity"]))
                conn.execute(
                    "UPDATE episodes SET last_seen = ?, count = ?, severity = ?, signal_id = ? "
                    "WHERE episode_key = ?",
                    (ts, new_count, merged_sev, signal_id, episode_key),
                )
                self._record_decision_stats(conn, DECISION_DEDUPED, source)
                conn.execute("COMMIT")
                return StormDecision(
                    decision=DECISION_DEDUPED,
                    reason="duplicate episode within dedup window",
                    parent_episode_key=str(existing["parent_episode_key"]) or episode_key,
                    occurrence_count=new_count,
                )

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
                    )
                    self._record_decision_stats(conn, DECISION_FOLDED, source)
                    conn.execute("COMMIT")
                    return StormDecision(
                        decision=DECISION_FOLDED,
                        reason=f"folded into active episode {parent_key}",
                        parent_episode_key=parent_key,
                    )

            if budget_per_hour > 0:
                window_start = ts - RATE_WINDOW_SECONDS
                conn.execute(
                    "DELETE FROM source_events WHERE source = ? AND ts <= ?",
                    (source, window_start),
                )
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt, MIN(ts) AS oldest FROM source_events "
                    "WHERE source = ? AND ts > ?",
                    (source, window_start),
                ).fetchone()
                used = int(row["cnt"]) if row is not None else 0
                if used >= budget_per_hour:
                    oldest = float(row["oldest"]) if row["oldest"] is not None else ts
                    retry_after = max(
                        MIN_RETRY_AFTER_SECONDS,
                        math.ceil((oldest + RATE_WINDOW_SECONDS) - ts),
                    )
                    self._record_decision_stats(conn, DECISION_RATE_LIMITED, source)
                    conn.execute("COMMIT")
                    return StormDecision(
                        decision=DECISION_RATE_LIMITED,
                        reason=f"source {source!r} reached hourly budget ({budget_per_hour})",
                        retry_after_seconds=retry_after,
                    )
                conn.execute(
                    "INSERT INTO source_events (source, ts) VALUES (?, ?)",
                    (source, ts),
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
                parent_episode_key="",
                title=title,
                first_seen=ts,
                last_seen=ts,
                resolved_at=None,
                count=1,
                folded_count=0,
            )
            self._prune_old_episodes(conn, ts)
            self._record_decision_stats(conn, DECISION_DISPATCH, source)
            conn.execute("COMMIT")
            return StormDecision(decision=DECISION_DISPATCH, reason="new episode")
        except Exception:
            conn.execute("ROLLBACK")
            raise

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

    def _handle_resolved(
        self,
        conn: sqlite3.Connection,
        existing: sqlite3.Row | None,
        signal: dict[str, Any],
        ts: float,
    ) -> StormDecision:
        episode_key = str(signal["episode_key"])
        if existing is None:
            return StormDecision(
                decision=DECISION_DEDUPED,
                reason="resolved signal with no active episode",
            )
        if existing["state"] == STATE_RESOLVED:
            return StormDecision(
                decision=DECISION_DEDUPED,
                reason="episode already resolved",
                parent_episode_key=str(existing["parent_episode_key"]) or episode_key,
                occurrence_count=int(existing["count"]),
            )
        if (ts - float(existing["last_seen"])) > self.config.resolved_window_seconds:
            return StormDecision(
                decision=DECISION_DEDUPED,
                reason="episode outside resolved update window",
            )
        new_count = int(existing["count"]) + 1
        conn.execute(
            "UPDATE episodes SET state = ?, resolved_at = ?, last_seen = ?, count = ? "
            "WHERE episode_key = ?",
            (STATE_RESOLVED, ts, ts, new_count, episode_key),
        )
        return StormDecision(
            decision=DECISION_RESOLVED_UPDATE,
            reason="resolved active episode",
            parent_episode_key=str(existing["parent_episode_key"]) or episode_key,
            occurrence_count=new_count,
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
    ) -> None:
        conn.execute(
            """
            INSERT INTO episodes (
                episode_key, signal_id, source, kind, adapter, state, severity,
                fold_key, parent_episode_key, title, first_seen, last_seen,
                resolved_at, count, folded_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                folded_count = excluded.folded_count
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
            ),
        )

    def _prune_old_episodes(self, conn: sqlite3.Connection, ts: float) -> None:
        if self.config.retention_seconds <= 0:
            return
        cutoff = ts - self.config.retention_seconds
        conn.execute(
            "DELETE FROM episodes WHERE state = ? AND last_seen < ?",
            (STATE_RESOLVED, cutoff),
        )

    def stats(self) -> dict[str, Any]:
        """Return aggregate storm-control counters and episode counts."""
        with self._lock:
            if self._memory_conn is not None:
                return self._stats_locked(self._memory_conn)
            assert self.db_path is not None
            conn = self._open_connection(str(self.db_path))
            try:
                return self._stats_locked(conn)
            finally:
                conn.close()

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
