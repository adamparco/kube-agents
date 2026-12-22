"""SQLite WAL-backed outcome store with covering indexes and JSONL mirroring.

Every core read query executes against an explicit index so SQLite never falls
back to a full table scan. Also provides read-only idempotent import of legacy
``audit_report_store`` envelopes and ``post_merge_records`` JSON/JSONL exports.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import schema

SQLITE_BUSY_TIMEOUT_MS = 5000
SQLITE_JOURNAL_SIZE_LIMIT_BYTES = 134217728
MAX_LEGACY_FILE_BYTES = 16 * 1024 * 1024
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 10000
SECONDS_TO_MS = 1000.0
SECONDS_PER_DAY = 86400.0
DEFAULT_RETENTION_DAYS = 90
DEFAULT_FINDINGS_RETENTION_DAYS = 30
DEFAULT_PRUNE_BATCH_SIZE = 2000
LAZY_PRUNE_INTERVAL_SECONDS = 3600.0
DEFAULT_MIN_REPEATED_OCCURRENCES = 3
DEFAULT_LIMIT_PER_CAPABILITY = 10
DEFAULT_MAX_SAMPLE_RUN_IDS = 10
PERCENTILE_95 = 0.95
LEGACY_POSTMERGE_PREFIX = "legacy-postmerge-"
ALLOWED_CHECKPOINT_MODES = frozenset({"PASSIVE", "FULL", "RESTART", "TRUNCATE"})
MIN_TIMESTAMP_SENTINEL = "0000-01-01T00:00:00Z"
LEGACY_NO_FORGE_REPO = "no_forge/local"
LEGACY_INTERNAL_DIRS = frozenset({"_declared", "_state", "_report", "run-starts"})
JSON_SUFFIX = ".json"
JSONL_SUFFIX = ".jsonl"
PRAGMA_JOURNAL_WAL = "PRAGMA journal_mode=WAL"
PRAGMA_SYNCHRONOUS_NORMAL = "PRAGMA synchronous=NORMAL"
PRAGMA_TEMP_STORE_MEMORY = "PRAGMA temp_store=MEMORY"
PRAGMA_JOURNAL_SIZE_LIMIT = f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}"
PRAGMA_FOREIGN_KEYS_ON = "PRAGMA foreign_keys=ON"
PRAGMA_BUSY_TIMEOUT = f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}"

ACTION_INSERTED = "inserted"
ACTION_UPDATED = "updated"
ACTION_UNCHANGED = "unchanged"

CREATE_OUTCOME_RUNS_SQL = """
CREATE TABLE IF NOT EXISTS outcome_runs (
    run_id TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    capability TEXT NOT NULL,
    capability_kind TEXT NOT NULL,
    criteria_revision TEXT NOT NULL,
    trigger_kind TEXT NOT NULL,
    trigger_id TEXT NOT NULL,
    status TEXT NOT NULL,
    pr_state TEXT NOT NULL,
    pr_edited_by_human INTEGER NOT NULL,
    latency_ms INTEGER NOT NULL,
    time_to_triage_s REAL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    token_cost_usd REAL NOT NULL,
    modeled_monthly_usd REAL NOT NULL,
    verified_monthly_usd REAL NOT NULL,
    findings_count INTEGER NOT NULL,
    findings_fixed INTEGER NOT NULL,
    incidents_avoided INTEGER NOT NULL,
    record_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

CREATE_RUN_FINDINGS_SQL = """
CREATE TABLE IF NOT EXISTS run_findings (
    run_id TEXT NOT NULL,
    capability TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    finding_key TEXT NOT NULL,
    PRIMARY KEY (run_id, finding_key),
    FOREIGN KEY (run_id) REFERENCES outcome_runs(run_id) ON DELETE CASCADE
)
"""

CREATE_DAILY_ROLLUPS_SQL = """
CREATE TABLE IF NOT EXISTS outcome_daily_rollups (
    day TEXT NOT NULL,
    capability TEXT NOT NULL,
    capability_kind TEXT NOT NULL,
    trigger_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    pr_state TEXT NOT NULL,
    pr_edited_by_human INTEGER NOT NULL,
    is_pr_review INTEGER NOT NULL,
    runs_count INTEGER NOT NULL,
    findings_total INTEGER NOT NULL,
    findings_fixed INTEGER NOT NULL,
    incidents_triaged INTEGER NOT NULL,
    incidents_avoided INTEGER NOT NULL,
    modeled_monthly_usd REAL NOT NULL,
    verified_monthly_usd REAL NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    token_cost_usd REAL NOT NULL,
    runs_with_cost INTEGER NOT NULL,
    PRIMARY KEY (
        day, capability, capability_kind, trigger_kind, status,
        pr_state, pr_edited_by_human, is_pr_review
    )
)
"""

CREATE_INDEX_STATEMENTS = (
    """
    CREATE INDEX IF NOT EXISTS idx_outcome_runs_timestamp_cov ON outcome_runs (
        timestamp, capability, capability_kind, trigger_kind, status, pr_state,
        pr_edited_by_human, time_to_triage_s, token_cost_usd, modeled_monthly_usd,
        verified_monthly_usd, findings_count, findings_fixed, incidents_avoided, run_id
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outcome_runs_capability_cov ON outcome_runs (
        capability, timestamp, status, pr_state, run_id
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outcome_runs_status_cov ON outcome_runs (
        status, timestamp, capability, pr_state, run_id
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outcome_runs_pr_state_cov ON outcome_runs (
        pr_state, timestamp, capability, status, pr_edited_by_human, run_id
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outcome_runs_triage ON outcome_runs (
        timestamp, time_to_triage_s
    ) WHERE time_to_triage_s IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outcome_runs_cap_triage ON outcome_runs (
        capability, timestamp, time_to_triage_s
    ) WHERE time_to_triage_s IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_run_findings_ts_cov ON run_findings (
        timestamp, capability, finding_key, run_id
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_run_findings_cap_key_ts ON run_findings (
        capability, finding_key, timestamp, run_id
    )
    """,
)

SELECT_BY_RUN_ID_SQL = "SELECT record_json FROM outcome_runs WHERE run_id = ?"

SELECT_WINDOW_METRICS_SQL = """
SELECT
    run_id,
    timestamp,
    capability,
    capability_kind,
    trigger_kind,
    status,
    pr_state,
    pr_edited_by_human,
    time_to_triage_s,
    token_cost_usd,
    modeled_monthly_usd,
    verified_monthly_usd,
    findings_count,
    findings_fixed,
    incidents_avoided
FROM outcome_runs
WHERE timestamp >= ? AND timestamp <= ?
"""

SELECT_BY_CAPABILITY_SQL = """
SELECT run_id, timestamp, capability, status, pr_state
FROM outcome_runs
WHERE capability = ? AND timestamp >= ?
ORDER BY timestamp DESC
LIMIT ?
"""

SELECT_BY_STATUS_SQL = """
SELECT run_id, timestamp, capability, status, pr_state
FROM outcome_runs
WHERE status = ? AND timestamp >= ?
ORDER BY timestamp DESC
LIMIT ?
"""

SELECT_BY_PR_STATE_SQL = """
SELECT run_id, timestamp, capability, status, pr_state, pr_edited_by_human
FROM outcome_runs
WHERE pr_state = ? AND timestamp >= ?
ORDER BY timestamp DESC
LIMIT ?
"""

SELECT_REPEATED_FINDINGS_SQL = """
SELECT capability, finding_key, run_id
FROM run_findings
WHERE timestamp >= ? AND timestamp <= ?
"""

UPSERT_RUN_SQL = """
INSERT INTO outcome_runs (
    run_id, timestamp, capability, capability_kind, criteria_revision,
    trigger_kind, trigger_id, status, pr_state, pr_edited_by_human,
    latency_ms, time_to_triage_s, input_tokens, output_tokens, token_cost_usd,
    modeled_monthly_usd, verified_monthly_usd, findings_count, findings_fixed,
    incidents_avoided, record_json, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(run_id) DO UPDATE SET
    timestamp = excluded.timestamp,
    capability = excluded.capability,
    capability_kind = excluded.capability_kind,
    criteria_revision = excluded.criteria_revision,
    trigger_kind = excluded.trigger_kind,
    trigger_id = excluded.trigger_id,
    status = excluded.status,
    pr_state = excluded.pr_state,
    pr_edited_by_human = excluded.pr_edited_by_human,
    latency_ms = excluded.latency_ms,
    time_to_triage_s = excluded.time_to_triage_s,
    input_tokens = excluded.input_tokens,
    output_tokens = excluded.output_tokens,
    token_cost_usd = excluded.token_cost_usd,
    modeled_monthly_usd = excluded.modeled_monthly_usd,
    verified_monthly_usd = excluded.verified_monthly_usd,
    findings_count = excluded.findings_count,
    findings_fixed = excluded.findings_fixed,
    incidents_avoided = excluded.incidents_avoided,
    record_json = excluded.record_json,
    updated_at = excluded.updated_at
"""

DELETE_RUN_FINDINGS_SQL = "DELETE FROM run_findings WHERE run_id = ?"
INSERT_RUN_FINDING_SQL = """
INSERT INTO run_findings (run_id, capability, timestamp, finding_key)
VALUES (?, ?, ?, ?)
"""

UPSERT_ROLLUP_DELTA_SQL = """
INSERT INTO outcome_daily_rollups (
    day, capability, capability_kind, trigger_kind, status,
    pr_state, pr_edited_by_human, is_pr_review,
    runs_count, findings_total, findings_fixed, incidents_triaged,
    incidents_avoided, modeled_monthly_usd, verified_monthly_usd,
    input_tokens, output_tokens, token_cost_usd, runs_with_cost
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(
    day, capability, capability_kind, trigger_kind, status,
    pr_state, pr_edited_by_human, is_pr_review
) DO UPDATE SET
    runs_count = runs_count + excluded.runs_count,
    findings_total = findings_total + excluded.findings_total,
    findings_fixed = findings_fixed + excluded.findings_fixed,
    incidents_triaged = incidents_triaged + excluded.incidents_triaged,
    incidents_avoided = incidents_avoided + excluded.incidents_avoided,
    modeled_monthly_usd = modeled_monthly_usd + excluded.modeled_monthly_usd,
    verified_monthly_usd = verified_monthly_usd + excluded.verified_monthly_usd,
    input_tokens = input_tokens + excluded.input_tokens,
    output_tokens = output_tokens + excluded.output_tokens,
    token_cost_usd = token_cost_usd + excluded.token_cost_usd,
    runs_with_cost = runs_with_cost + excluded.runs_with_cost
"""

DELETE_EMPTY_ROLLUP_SQL = """
DELETE FROM outcome_daily_rollups
WHERE day = ? AND capability = ? AND capability_kind = ? AND trigger_kind = ?
  AND status = ? AND pr_state = ? AND pr_edited_by_human = ? AND is_pr_review = ?
  AND runs_count <= 0
"""

BACKFILL_ROLLUPS_SQL = """
INSERT INTO outcome_daily_rollups (
    day, capability, capability_kind, trigger_kind, status,
    pr_state, pr_edited_by_human, is_pr_review,
    runs_count, findings_total, findings_fixed, incidents_triaged,
    incidents_avoided, modeled_monthly_usd, verified_monthly_usd,
    input_tokens, output_tokens, token_cost_usd, runs_with_cost
)
SELECT
    substr(timestamp, 1, 10) AS day,
    capability,
    capability_kind,
    trigger_kind,
    status,
    pr_state,
    pr_edited_by_human,
    CASE WHEN trigger_kind = 'pr' AND substr(run_id, 1, 17) != 'legacy-postmerge-' THEN 1 ELSE 0 END AS is_pr_review,
    COUNT(*) AS runs_count,
    SUM(findings_count) AS findings_total,
    SUM(findings_fixed) AS findings_fixed,
    SUM(CASE WHEN trigger_kind = 'event' OR capability_kind = 'responder' OR time_to_triage_s IS NOT NULL THEN 1 ELSE 0 END) AS incidents_triaged,
    SUM(incidents_avoided) AS incidents_avoided,
    SUM(modeled_monthly_usd) AS modeled_monthly_usd,
    SUM(verified_monthly_usd) AS verified_monthly_usd,
    SUM(input_tokens) AS input_tokens,
    SUM(output_tokens) AS output_tokens,
    SUM(token_cost_usd) AS token_cost_usd,
    SUM(CASE WHEN token_cost_usd > 0 THEN 1 ELSE 0 END) AS runs_with_cost
FROM outcome_runs
GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
"""

SELECT_AGGREGATE_RUNS_SQL = """
SELECT
    capability,
    status,
    pr_state,
    pr_edited_by_human,
    CASE WHEN trigger_kind = 'pr' AND substr(run_id, 1, 17) != 'legacy-postmerge-' THEN 1 ELSE 0 END AS is_pr_review,
    COUNT(*) AS runs_count,
    SUM(findings_count) AS findings_total,
    SUM(findings_fixed) AS findings_fixed,
    SUM(CASE WHEN trigger_kind = 'event' OR capability_kind = 'responder' OR time_to_triage_s IS NOT NULL THEN 1 ELSE 0 END) AS incidents_triaged,
    SUM(incidents_avoided) AS incidents_avoided,
    SUM(modeled_monthly_usd) AS modeled_monthly_usd,
    SUM(CASE WHEN status != 'reverted' THEN verified_monthly_usd ELSE 0.0 END) AS verified_monthly_usd,
    SUM(token_cost_usd) AS token_cost_usd,
    SUM(CASE WHEN token_cost_usd > 0 THEN 1 ELSE 0 END) AS runs_with_cost,
    SUM(CASE WHEN time_to_triage_s IS NOT NULL THEN 1 ELSE 0 END) AS triage_count
FROM outcome_runs
WHERE timestamp >= ? AND timestamp <= ?
GROUP BY capability, status, pr_state, pr_edited_by_human, is_pr_review
"""

SELECT_AGGREGATE_ROLLUPS_SQL = """
SELECT
    capability,
    status,
    pr_state,
    pr_edited_by_human,
    is_pr_review,
    SUM(runs_count) AS runs_count,
    SUM(findings_total) AS findings_total,
    SUM(findings_fixed) AS findings_fixed,
    SUM(incidents_triaged) AS incidents_triaged,
    SUM(incidents_avoided) AS incidents_avoided,
    SUM(modeled_monthly_usd) AS modeled_monthly_usd,
    SUM(CASE WHEN status != 'reverted' THEN verified_monthly_usd ELSE 0.0 END) AS verified_monthly_usd,
    SUM(token_cost_usd) AS token_cost_usd,
    SUM(runs_with_cost) AS runs_with_cost
FROM outcome_daily_rollups
WHERE day >= ? AND day <= ?
GROUP BY capability, status, pr_state, pr_edited_by_human, is_pr_review
"""

SELECT_TRIAGE_COUNTS_BY_CAP_SQL = """
SELECT capability, COUNT(*) AS cnt
FROM outcome_runs
WHERE timestamp >= ? AND timestamp <= ? AND time_to_triage_s IS NOT NULL
GROUP BY capability
"""

SELECT_TRIAGE_AT_OFFSET_SQL = """
SELECT time_to_triage_s
FROM outcome_runs
WHERE timestamp >= ? AND timestamp <= ? AND time_to_triage_s IS NOT NULL
ORDER BY time_to_triage_s ASC
LIMIT ? OFFSET ?
"""

SELECT_CAP_TRIAGE_AT_OFFSET_SQL = """
SELECT time_to_triage_s
FROM outcome_runs
WHERE capability = ? AND timestamp >= ? AND timestamp <= ? AND time_to_triage_s IS NOT NULL
ORDER BY time_to_triage_s ASC
LIMIT ? OFFSET ?
"""

SELECT_REPEATED_FINDINGS_GROUPED_SQL = """
SELECT capability, finding_key, COUNT(*) AS cnt
FROM run_findings
WHERE timestamp >= ? AND timestamp <= ?
GROUP BY capability, finding_key
HAVING COUNT(*) >= ?
ORDER BY cnt DESC, capability ASC, finding_key ASC
"""

SELECT_FINDING_SAMPLE_RUN_IDS_SQL = """
SELECT run_id
FROM run_findings
WHERE capability = ? AND finding_key = ? AND timestamp >= ? AND timestamp <= ?
ORDER BY run_id ASC
LIMIT ?
"""

PRUNE_FINDINGS_BATCH_SQL = """
DELETE FROM run_findings
WHERE rowid IN (
    SELECT rowid FROM run_findings WHERE timestamp < ? LIMIT ?
)
"""

PRUNE_RUNS_BATCH_SQL = """
DELETE FROM outcome_runs
WHERE rowid IN (
    SELECT rowid FROM outcome_runs WHERE timestamp < ? LIMIT ?
)
"""

CORE_QUERY_PLAN_SPECS: tuple[tuple[str, str, tuple[Any, ...]], ...] = (
    ("get_run", SELECT_BY_RUN_ID_SQL, ("run-1",)),
    ("query_window", SELECT_WINDOW_METRICS_SQL, ("2026-01-01T00:00:00Z", "2026-12-31T23:59:59Z")),
    ("query_by_capability", SELECT_BY_CAPABILITY_SQL, ("audit-a", "2026-01-01T00:00:00Z", 50)),
    ("query_by_status", SELECT_BY_STATUS_SQL, ("verified", "2026-01-01T00:00:00Z", 50)),
    ("query_by_pr_state", SELECT_BY_PR_STATE_SQL, ("merged", "2026-01-01T00:00:00Z", 50)),
    ("query_repeated_findings", SELECT_REPEATED_FINDINGS_SQL, ("2026-01-01T00:00:00Z", "2026-12-31T23:59:59Z")),
)

POST_MERGE_MARKER_KEYS = frozenset(
    {"outcome", "merged_at", "applied_at", "health_result", "reverted_at", "human_edited", "closed_at", "opened_at"}
)
AUDIT_MARKER_KEYS = frozenset({"finished_at", "status", "current_ids", "document", "ledger_body"})
POST_MERGE_VERIFIED_OUTCOMES = frozenset({"verified_fixed", "verified_healthy"})
POST_MERGE_BLOCKED_OUTCOMES = frozenset({"not_applied", "applied_not_rechecked"})
AUDIT_ERROR_STATUSES = frozenset({"error", "failed"})
AUDIT_BLOCKED_STATUSES = frozenset({"no_forge", "blocked"})
AUDIT_CLEAN_STATUSES = frozenset({"clean", "ok"})
AUDIT_PHASE_TIMER_KEYS = ("inspect_s", "publish_s", "collect_s")
LEGACY_ORIGIN_TO_TRIGGER = {
    "event": schema.TRIGGER_EVENT,
    "drift": schema.TRIGGER_EVENT,
    "scheduled": schema.TRIGGER_SCHEDULE,
    "schedule": schema.TRIGGER_SCHEDULE,
    "audit": schema.TRIGGER_SCHEDULE,
    "chat": schema.TRIGGER_CHAT,
    "console": schema.TRIGGER_CHAT,
    "api": schema.TRIGGER_CHAT,
    "issue": schema.TRIGGER_PR,
    "pr": schema.TRIGGER_PR,
}


def _rollup_parts(
    rec: dict[str, Any],
) -> tuple[tuple[Any, ...], tuple[int | float, ...]]:
    """Return ``(primary_key_tuple, metrics_tuple)`` for a normalized outcome record."""
    trigger_kind = str(rec["trigger_kind"])
    capability_kind = str(rec["capability_kind"])
    run_id = str(rec["run_id"])
    pr = rec["pr"]
    impact = rec["impact"]
    usage = rec["token_usage"]
    is_pr_review = 1 if (trigger_kind == schema.TRIGGER_PR and not run_id.startswith(LEGACY_POSTMERGE_PREFIX)) else 0
    incidents_triaged = (
        1
        if (
            trigger_kind == schema.TRIGGER_EVENT
            or capability_kind == schema.CAPABILITY_KIND_RESPONDER
            or rec.get("time_to_triage_s") is not None
        )
        else 0
    )
    cost_usd = float(usage["cost_usd"])
    key = (
        str(rec["timestamp"])[:10],
        str(rec["capability"]),
        capability_kind,
        trigger_kind,
        str(rec["status"]),
        str(pr["state"]),
        1 if pr["edited_by_human"] else 0,
        is_pr_review,
    )
    metrics: tuple[int | float, ...] = (
        1,
        int(impact["findings_count"]),
        int(impact["findings_fixed"]),
        incidents_triaged,
        int(impact["incidents_avoided"]),
        float(impact["modeled_monthly_usd"]),
        float(impact["verified_monthly_usd"]),
        int(usage["input_tokens"]),
        int(usage["output_tokens"]),
        cost_usd,
        1 if cost_usd > 0.0 else 0,
    )
    return key, metrics


def _apply_rollup_update(
    conn: sqlite3.Connection,
    old_rec: dict[str, Any] | None,
    new_rec: dict[str, Any],
) -> None:
    new_key, new_metrics = _rollup_parts(new_rec)
    if old_rec is None:
        conn.execute(UPSERT_ROLLUP_DELTA_SQL, (*new_key, *new_metrics))
        return
    old_key, old_metrics = _rollup_parts(old_rec)
    if old_key == new_key:
        delta = tuple(n - o for n, o in zip(new_metrics, old_metrics))
        if any(val != 0 for val in delta):
            conn.execute(UPSERT_ROLLUP_DELTA_SQL, (*new_key, *delta))
        return
    neg_old = tuple(-o for o in old_metrics)
    conn.execute(UPSERT_ROLLUP_DELTA_SQL, (*old_key, *neg_old))
    conn.execute(DELETE_EMPTY_ROLLUP_SQL, old_key)
    conn.execute(UPSERT_ROLLUP_DELTA_SQL, (*new_key, *new_metrics))


def _query_triage_percentiles(
    conn: sqlite3.Connection,
    count: int,
    sql: str,
    prefix_params: tuple[Any, ...],
) -> dict[str, float | None]:
    if count <= 0:
        return {"median": None, "p95": None}
    if count % 2 == 1:
        med_rows = conn.execute(sql, (*prefix_params, 1, count // 2)).fetchall()
        median: float | None = float(med_rows[0][0]) if med_rows else None
    else:
        med_rows = conn.execute(sql, (*prefix_params, 2, (count // 2) - 1)).fetchall()
        if len(med_rows) == 2:
            median = (float(med_rows[0][0]) + float(med_rows[1][0])) / 2.0
        elif len(med_rows) == 1:
            median = float(med_rows[0][0])
        else:
            median = None
    p95_offset = max(0, min(count - 1, math.ceil(PERCENTILE_95 * count) - 1))
    p95_rows = conn.execute(sql, (*prefix_params, 1, p95_offset)).fetchall()
    p95: float | None = float(p95_rows[0][0]) if p95_rows else None
    return {"median": median, "p95": p95}


class OutcomeStore:
    """Thread-safe SQLite store for ``kube-agents.outcome/v1`` records."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._write_lock = self._lock
        self._conn: sqlite3.Connection | None = None
        self._last_prune_monotonic = time.monotonic()
        self._last_prune_cutoff_iso: str | None = None
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=SQLITE_BUSY_TIMEOUT_MS / SECONDS_TO_MS,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(PRAGMA_BUSY_TIMEOUT)
        conn.execute(PRAGMA_FOREIGN_KEYS_ON)
        conn.execute(PRAGMA_SYNCHRONOUS_NORMAL)
        conn.execute(PRAGMA_TEMP_STORE_MEMORY)
        conn.execute(PRAGMA_JOURNAL_SIZE_LIMIT)
        return conn

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = self._connect()
        return self._conn

    def close(self) -> None:
        """Close the persistent SQLite connection if open."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def init_db(self) -> None:
        """Create parent directory, enable WAL mode, and initialize tables and indexes."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._get_conn()
            conn.execute(PRAGMA_JOURNAL_WAL)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(CREATE_OUTCOME_RUNS_SQL)
                conn.execute(CREATE_RUN_FINDINGS_SQL)
                conn.execute(CREATE_DAILY_ROLLUPS_SQL)
                for stmt in CREATE_INDEX_STATEMENTS:
                    conn.execute(stmt)
                has_rollup = conn.execute(
                    "SELECT 1 FROM outcome_daily_rollups LIMIT 1"
                ).fetchone()
                if has_rollup is None:
                    has_run = conn.execute("SELECT 1 FROM outcome_runs LIMIT 1").fetchone()
                    if has_run is not None:
                        conn.execute(BACKFILL_ROLLUPS_SQL)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def journal_mode(self) -> str:
        """Return the active SQLite journal mode (lowercase)."""
        with self._lock:
            row = self._get_conn().execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""

    def explain_core_queries(self) -> dict[str, list[str]]:
        """Return ``EXPLAIN QUERY PLAN`` detail strings for every core query."""
        plans: dict[str, list[str]] = {}
        with self._lock:
            conn = self._get_conn()
            for name, sql, params in CORE_QUERY_PLAN_SPECS:
                rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                plans[name] = [str(row["detail"]) for row in rows]
        return plans

    def record(
        self,
        raw: Any,
        *,
        jsonl_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Validate and idempotently upsert an outcome record by ``run_id``."""
        if not isinstance(raw, dict):
            raise schema.ValidationError("outcome record must be a JSON object")
        run_id = schema.validate_run_id(raw.get("run_id"))
        mirror = Path(jsonl_path) if jsonl_path is not None else None
        if mirror is not None:
            mirror.parent.mkdir(parents=True, exist_ok=True)

        should_prune = False
        with self._lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing_row = conn.execute(SELECT_BY_RUN_ID_SQL, (run_id,)).fetchone()
                candidate_raw = raw
                existing_canonical: str | None = None
                existing_obj: dict[str, Any] | None = None
                if existing_row is not None:
                    existing_canonical = str(existing_row["record_json"])
                    existing_obj = json.loads(existing_canonical)
                    candidate_raw = schema.merge_lifecycle_update(existing_obj, raw)

                normalized = schema.validate_and_normalize_outcome(candidate_raw)
                encoded = schema.canonical_json(normalized)

                if existing_canonical is not None and existing_canonical == encoded:
                    conn.execute("COMMIT")
                    return {"run_id": run_id, "action": ACTION_UNCHANGED, "record": normalized}

                action = ACTION_INSERTED if existing_canonical is None else ACTION_UPDATED
                now_iso = schema.utc_now_iso()
                usage = normalized["token_usage"]
                pr = normalized["pr"]
                impact = normalized["impact"]
                conn.execute(
                    UPSERT_RUN_SQL,
                    (
                        normalized["run_id"],
                        normalized["timestamp"],
                        normalized["capability"],
                        normalized["capability_kind"],
                        normalized["criteria_revision"],
                        normalized["trigger_kind"],
                        normalized["trigger_id"],
                        normalized["status"],
                        pr["state"],
                        1 if pr["edited_by_human"] else 0,
                        normalized["latency_ms"],
                        normalized["time_to_triage_s"],
                        usage["input_tokens"],
                        usage["output_tokens"],
                        usage["cost_usd"],
                        impact["modeled_monthly_usd"],
                        impact["verified_monthly_usd"],
                        impact["findings_count"],
                        impact["findings_fixed"],
                        impact["incidents_avoided"],
                        encoded,
                        now_iso,
                    ),
                )
                conn.execute(DELETE_RUN_FINDINGS_SQL, (run_id,))
                finding_keys = schema.extract_unresolved_finding_keys(normalized)
                if finding_keys:
                    conn.executemany(
                        INSERT_RUN_FINDING_SQL,
                        [
                            (run_id, normalized["capability"], normalized["timestamp"], key)
                            for key in finding_keys
                        ],
                    )
                _apply_rollup_update(conn, existing_obj, normalized)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            if mirror is not None:
                with mirror.open("a", encoding="utf-8") as handle:
                    handle.write(encoded + "\n")

            if time.monotonic() - self._last_prune_monotonic >= LAZY_PRUNE_INTERVAL_SECONDS:
                should_prune = True

        if should_prune:
            prune_stats = self.prune_old_runs()
            if prune_stats["runs_deleted"] > 0 or prune_stats["findings_deleted"] > 0:
                self.checkpoint(mode="PASSIVE")

        return {"run_id": run_id, "action": action, "record": normalized}

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Fetch a normalized outcome record by ``run_id``, or ``None`` if absent."""
        validated = schema.validate_run_id(run_id)
        with self._lock:
            row = self._get_conn().execute(SELECT_BY_RUN_ID_SQL, (validated,)).fetchone()
            return json.loads(str(row["record_json"])) if row is not None else None

    def query_window(self, start_iso: str, end_iso: str) -> list[dict[str, Any]]:
        """Fetch indexed metric projections for runs inside ``[start_iso, end_iso]``."""
        with self._lock:
            rows = self._get_conn().execute(SELECT_WINDOW_METRICS_SQL, (start_iso, end_iso)).fetchall()
            return [dict(row) for row in rows]

    def _should_use_rollups(
        self, conn: sqlite3.Connection, start_iso: str, end_iso: str
    ) -> bool:
        try:
            span_seconds = (
                schema.parse_timestamp(end_iso, "end_iso")
                - schema.parse_timestamp(start_iso, "start_iso")
            ).total_seconds()
            if span_seconds > schema.MAX_RAW_WINDOW_DAYS * SECONDS_PER_DAY:
                return True
        except schema.ValidationError:
            pass
        if self._last_prune_cutoff_iso is not None and start_iso < self._last_prune_cutoff_iso:
            return True
        start_day = start_iso[:10]
        end_day = end_iso[:10]
        min_run_row = conn.execute("SELECT MIN(timestamp) AS min_ts FROM outcome_runs").fetchone()
        min_run_ts = str(min_run_row["min_ts"]) if min_run_row and min_run_row["min_ts"] else None
        if min_run_ts is None:
            has_rollup = conn.execute(
                "SELECT 1 FROM outcome_daily_rollups WHERE day >= ? AND day <= ? LIMIT 1",
                (start_day, end_day),
            ).fetchone()
            return has_rollup is not None
        min_run_day = min_run_ts[:10]
        earlier_rollup = conn.execute(
            "SELECT 1 FROM outcome_daily_rollups WHERE day >= ? AND day < ? LIMIT 1",
            (start_day, min_run_day),
        ).fetchone()
        if earlier_rollup is not None:
            return True
        if start_day <= min_run_day <= end_day:
            rollup_cnt_row = conn.execute(
                "SELECT COALESCE(SUM(runs_count), 0) AS cnt FROM outcome_daily_rollups WHERE day = ?",
                (min_run_day,),
            ).fetchone()
            raw_cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM outcome_runs WHERE timestamp >= ? AND timestamp <= ?",
                (f"{min_run_day}T00:00:00Z", f"{min_run_day}T23:59:59Z"),
            ).fetchone()
            if rollup_cnt_row and raw_cnt_row and int(rollup_cnt_row["cnt"]) > int(raw_cnt_row["cnt"]):
                return True
        return False

    def aggregate_window(self, start_iso: str, end_iso: str) -> dict[str, Any]:
        """Aggregate metrics over ``[start_iso, end_iso]`` via SQL ``GROUP BY``.

        Uses ``outcome_runs`` directly for exact timestamp semantics on unpruned
        windows ``<= 90d`` and switches to ``outcome_daily_rollups`` for longer
        or partially pruned windows.
        """
        with self._lock:
            conn = self._get_conn()
            use_rollups = self._should_use_rollups(conn, start_iso, end_iso)
            if use_rollups:
                raw_rows = conn.execute(
                    SELECT_AGGREGATE_ROLLUPS_SQL, (start_iso[:10], end_iso[:10])
                ).fetchall()
                source = "rollups"
            else:
                raw_rows = conn.execute(SELECT_AGGREGATE_RUNS_SQL, (start_iso, end_iso)).fetchall()
                source = "runs"

            groups: list[dict[str, Any]] = []
            triage_counts_by_cap: dict[str, int] = {}
            total_triage_count = 0
            for row in raw_rows:
                entry = {
                    "capability": str(row["capability"]),
                    "status": str(row["status"]),
                    "pr_state": str(row["pr_state"]),
                    "pr_edited_by_human": int(row["pr_edited_by_human"]),
                    "is_pr_review": int(row["is_pr_review"]),
                    "runs_count": int(row["runs_count"] or 0),
                    "findings_total": int(row["findings_total"] or 0),
                    "findings_fixed": int(row["findings_fixed"] or 0),
                    "incidents_triaged": int(row["incidents_triaged"] or 0),
                    "incidents_avoided": int(row["incidents_avoided"] or 0),
                    "modeled_monthly_usd": float(row["modeled_monthly_usd"] or 0.0),
                    "verified_monthly_usd": float(row["verified_monthly_usd"] or 0.0),
                    "token_cost_usd": float(row["token_cost_usd"] or 0.0),
                    "runs_with_cost": int(row["runs_with_cost"] or 0),
                }
                groups.append(entry)
                if not use_rollups:
                    tc = int(row["triage_count"] or 0)
                    if tc > 0:
                        total_triage_count += tc
                        cap = entry["capability"]
                        triage_counts_by_cap[cap] = triage_counts_by_cap.get(cap, 0) + tc

            if use_rollups:
                for row in conn.execute(
                    SELECT_TRIAGE_COUNTS_BY_CAP_SQL, (start_iso, end_iso)
                ).fetchall():
                    cnt = int(row["cnt"] or 0)
                    if cnt > 0:
                        triage_counts_by_cap[str(row["capability"])] = cnt
                        total_triage_count += cnt

            triage_percentiles = _query_triage_percentiles(
                conn, total_triage_count, SELECT_TRIAGE_AT_OFFSET_SQL, (start_iso, end_iso)
            )
            triage_by_cap: dict[str, dict[str, float | None]] = {}
            for cap, cnt in sorted(triage_counts_by_cap.items()):
                triage_by_cap[cap] = _query_triage_percentiles(
                    conn, cnt, SELECT_CAP_TRIAGE_AT_OFFSET_SQL, (cap, start_iso, end_iso)
                )

            return {
                "source": source,
                "groups": groups,
                "triage_percentiles": triage_percentiles,
                "triage_percentiles_by_capability": triage_by_cap,
            }

    def query_repeated_findings_sql(
        self,
        start_iso: str,
        end_iso: str,
        *,
        min_occurrences: int = DEFAULT_MIN_REPEATED_OCCURRENCES,
        limit_per_capability: int = DEFAULT_LIMIT_PER_CAPABILITY,
        max_sample_run_ids: int = DEFAULT_MAX_SAMPLE_RUN_IDS,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return repeated unresolved findings grouped in SQL with bounded sample ``run_ids``."""
        min_occ = max(1, int(min_occurrences))
        cap_limit = max(1, int(limit_per_capability))
        sample_limit = max(0, int(max_sample_run_ids))
        with self._lock:
            conn = self._get_conn()
            selected: dict[str, list[tuple[str, int]]] = {}
            cursor = conn.execute(
                SELECT_REPEATED_FINDINGS_GROUPED_SQL, (start_iso, end_iso, min_occ)
            )
            for row in cursor:
                cap = str(row["capability"])
                bucket = selected.setdefault(cap, [])
                if len(bucket) >= cap_limit:
                    continue
                bucket.append((str(row["finding_key"]), int(row["cnt"])))

            result: dict[str, list[dict[str, Any]]] = {}
            for cap in sorted(selected):
                entries: list[dict[str, Any]] = []
                for finding_key, count in selected[cap]:
                    sample_ids: list[str] = []
                    if sample_limit > 0:
                        sample_rows = conn.execute(
                            SELECT_FINDING_SAMPLE_RUN_IDS_SQL,
                            (cap, finding_key, start_iso, end_iso, sample_limit),
                        ).fetchall()
                        sample_ids = [str(r["run_id"]) for r in sample_rows]
                    entries.append(
                        {
                            "finding_key": finding_key,
                            "occurrences": count,
                            "run_ids": sample_ids,
                        }
                    )
                result[cap] = entries
            return result

    def prune_old_runs(
        self,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        findings_retention_days: int = DEFAULT_FINDINGS_RETENTION_DAYS,
        batch_size: int = DEFAULT_PRUNE_BATCH_SIZE,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Delete expired raw rows in bounded batches while preserving daily rollups."""
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 0:
            raise schema.ValidationError("retention_days must be an integer >= 0")
        if (
            isinstance(findings_retention_days, bool)
            or not isinstance(findings_retention_days, int)
            or findings_retention_days < 0
        ):
            raise schema.ValidationError("findings_retention_days must be an integer >= 0")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
            raise schema.ValidationError("batch_size must be an integer >= 1")

        now_dt = (
            schema.parse_timestamp(now_iso, "now_iso")
            if now_iso is not None
            else datetime.now(timezone.utc)
        )
        runs_cutoff = (now_dt - timedelta(days=retention_days)).strftime(schema.UTC_ISO_FORMAT)
        findings_cutoff = (now_dt - timedelta(days=findings_retention_days)).strftime(
            schema.UTC_ISO_FORMAT
        )
        runs_deleted = 0
        findings_deleted = 0

        with self._lock:
            conn = self._get_conn()
            while True:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(PRUNE_FINDINGS_BATCH_SQL, (findings_cutoff, batch_size))
                    removed = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                findings_deleted += removed
                if removed < batch_size:
                    break

            while True:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(PRUNE_RUNS_BATCH_SQL, (runs_cutoff, batch_size))
                    removed = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                runs_deleted += removed
                if removed < batch_size:
                    break

            self._last_prune_monotonic = time.monotonic()
            if runs_deleted > 0:
                if self._last_prune_cutoff_iso is None or runs_cutoff > self._last_prune_cutoff_iso:
                    self._last_prune_cutoff_iso = runs_cutoff

        return {
            "runs_deleted": runs_deleted,
            "findings_deleted": findings_deleted,
            "runs_cutoff": runs_cutoff,
            "findings_cutoff": findings_cutoff,
            "retention_days": retention_days,
            "findings_retention_days": findings_retention_days,
        }

    def checkpoint(self, mode: str = "PASSIVE") -> dict[str, int | str]:
        """Run ``PRAGMA wal_checkpoint(<mode>)`` on the SQLite database."""
        normalized_mode = str(mode).strip().upper()
        if normalized_mode not in ALLOWED_CHECKPOINT_MODES:
            raise schema.ValidationError(
                f"checkpoint mode must be one of {sorted(ALLOWED_CHECKPOINT_MODES)}, got {mode!r}"
            )
        with self._lock:
            row = self._get_conn().execute(f"PRAGMA wal_checkpoint({normalized_mode})").fetchone()
            if row is None:
                return {"mode": normalized_mode, "busy": 0, "log": 0, "checkpointed": 0}
            return {
                "mode": normalized_mode,
                "busy": int(row[0]),
                "log": int(row[1]),
                "checkpointed": int(row[2]),
            }

    def query_by_capability(
        self,
        capability: str,
        *,
        since_iso: str = MIN_TIMESTAMP_SENTINEL,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[dict[str, Any]]:
        """List run summaries for one capability using its covering index."""
        bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
        with self._lock:
            rows = (
                self._get_conn()
                .execute(SELECT_BY_CAPABILITY_SQL, (capability, since_iso, bounded))
                .fetchall()
            )
            return [dict(row) for row in rows]

    def query_by_status(
        self,
        status: str,
        *,
        since_iso: str = MIN_TIMESTAMP_SENTINEL,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[dict[str, Any]]:
        """List run summaries for one status using its covering index."""
        bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
        with self._lock:
            rows = (
                self._get_conn()
                .execute(SELECT_BY_STATUS_SQL, (status, since_iso, bounded))
                .fetchall()
            )
            return [dict(row) for row in rows]

    def query_by_pr_state(
        self,
        pr_state: str,
        *,
        since_iso: str = MIN_TIMESTAMP_SENTINEL,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[dict[str, Any]]:
        """List run summaries for one PR state using its covering index."""
        bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
        with self._lock:
            rows = (
                self._get_conn()
                .execute(SELECT_BY_PR_STATE_SQL, (pr_state, since_iso, bounded))
                .fetchall()
            )
            return [dict(row) for row in rows]

    def query_unresolved_findings(
        self, start_iso: str, end_iso: str
    ) -> dict[str, dict[str, list[str]]]:
        """Return ``{capability: {finding_key: [run_id, ...]}}`` in ``[start_iso, end_iso]``."""
        grouped: dict[str, dict[str, set[str]]] = {}
        with self._lock:
            rows = (
                self._get_conn()
                .execute(SELECT_REPEATED_FINDINGS_SQL, (start_iso, end_iso))
                .fetchall()
            )
        for row in rows:
            cap = str(row["capability"])
            key = str(row["finding_key"])
            run_id = str(row["run_id"])
            grouped.setdefault(cap, {}).setdefault(key, set()).add(run_id)
        return {
            cap: {key: sorted(run_ids) for key, run_ids in sorted(findings.items())}
            for cap, findings in sorted(grouped.items())
        }


def _convert_audit_envelope(obj: dict[str, Any]) -> dict[str, Any]:
    audit_id = str(obj.get("audit_id") or "").strip()
    if not audit_id:
        raise schema.ValidationError("legacy audit envelope missing audit_id")
    raw_repo = str(obj.get("repo") or "").strip()
    repo = "" if raw_repo == LEGACY_NO_FORGE_REPO else raw_repo
    raw_ts = obj.get("finished_at") or obj.get("started_at")
    timestamp = schema.normalize_timestamp(raw_ts, "finished_at")
    raw_status = str(obj.get("status") or "").strip().lower()
    current_ids = [str(item).strip() for item in (obj.get("current_ids") or []) if str(item).strip()]
    resolved_ids = [str(item).strip() for item in (obj.get("resolved_ids") or []) if str(item).strip()]
    if not current_ids and isinstance(obj.get("document"), dict):
        doc_findings = obj["document"].get("findings")
        if isinstance(doc_findings, list):
            for idx, entry in enumerate(doc_findings):
                if isinstance(entry, dict) and entry.get("id"):
                    current_ids.append(str(entry["id"]).strip())
                elif isinstance(entry, dict):
                    current_ids.append(f"{audit_id}-finding-{idx}")
    findings_count = len(current_ids)
    findings_fixed = 0 if obj.get("delta_known") is False else len(resolved_ids)
    if raw_status in AUDIT_ERROR_STATUSES:
        status = schema.STATUS_ERROR
    elif raw_status in AUDIT_BLOCKED_STATUSES:
        status = schema.STATUS_BLOCKED
    elif findings_count > 0:
        status = schema.STATUS_FINDINGS
    elif raw_status in AUDIT_CLEAN_STATUSES or findings_count == 0:
        status = schema.STATUS_CLEAN
    else:
        status = schema.STATUS_CLEAN
    total_seconds = 0.0
    for key in AUDIT_PHASE_TIMER_KEYS:
        val = obj.get(key)
        if not isinstance(val, bool) and isinstance(val, (int, float)) and val > 0:
            total_seconds += float(val)
    evidence_refs: list[str] = []
    issue_url = str(obj.get("issue_url") or "").strip()
    if issue_url:
        evidence_refs.append(issue_url)
    for pr_list_key in ("prs_opened", "pr_urls", "opened_pr_urls"):
        urls = obj.get(pr_list_key)
        if isinstance(urls, list):
            for url in urls:
                if isinstance(url, str) and url.strip():
                    evidence_refs.append(url.strip())
    seed = f"{audit_id}|{raw_repo}|{timestamp}|{raw_status}"
    run_id = f"legacy-audit-{schema.sha256_hex(seed)[:schema.DIGEST_PREFIX_LEN]}"
    return {
        "schema": schema.OUTCOME_SCHEMA,
        "run_id": run_id,
        "timestamp": timestamp,
        "capability": audit_id,
        "capability_kind": "audit",
        "criteria_revision": str(obj.get("criteria_revision") or ""),
        "trigger_kind": schema.TRIGGER_SCHEDULE if obj.get("scheduled") else schema.TRIGGER_CHAT,
        "trigger_id": str(obj.get("run_id") or ""),
        "scope": {"clusters": [], "namespaces": [], "repo": repo},
        "status": status,
        "command_receipts": [],
        "evidence_refs": sorted(set(evidence_refs))[: schema.MAX_LIST_ITEMS],
        "finding_ids": sorted(set(current_ids))[: schema.MAX_LIST_ITEMS],
        "token_usage": {"input_tokens": 0, "output_tokens": 0, "model": "", "cost_usd": 0.0},
        "latency_ms": int(round(total_seconds * SECONDS_TO_MS)),
        "time_to_triage_s": None,
        "pr": {
            "forge": "",
            "repo": repo,
            "number": None,
            "url": "",
            "state": schema.PR_STATE_NONE,
            "edited_by_human": False,
            "risk_level": "",
        },
        "impact": {
            "modeled_monthly_usd": 0.0,
            "verified_monthly_usd": 0.0,
            "findings_count": findings_count,
            "findings_fixed": findings_fixed,
            "incidents_avoided": 0,
            "unit_notes": "Imported from legacy audit_report_store envelope.",
        },
        "verdict_summary": (
            f"Legacy audit {audit_id}: status={raw_status or status}, "
            f"current={findings_count}, resolved={findings_fixed}"
        ),
    }


def _convert_post_merge_record(obj: dict[str, Any]) -> dict[str, Any]:
    url = str(obj.get("url") or "").strip()
    repo = str(obj.get("repo") or "").strip()
    number = obj.get("number")
    if isinstance(number, bool) or (number is not None and not isinstance(number, int)):
        raise schema.ValidationError("legacy post_merge record has invalid number")
    kind = str(obj.get("kind") or "post-merge").strip() or "post-merge"
    raw_ts = (
        obj.get("outcome_at")
        or obj.get("reverted_at")
        or obj.get("merged_at")
        or obj.get("closed_at")
        or obj.get("opened_at")
    )
    timestamp = schema.normalize_timestamp(raw_ts, "post_merge timestamp")
    outcome = str(obj.get("outcome") or "").strip().lower()
    if obj.get("reverted_at"):
        status = schema.STATUS_REVERTED
    elif outcome in POST_MERGE_VERIFIED_OUTCOMES:
        status = schema.STATUS_VERIFIED
    elif outcome == "still_broken":
        status = schema.STATUS_ERROR
    elif outcome in POST_MERGE_BLOCKED_OUTCOMES:
        status = schema.STATUS_BLOCKED
    else:
        status = schema.STATUS_PROPOSED

    if obj.get("merged_at"):
        pr_state = schema.PR_STATE_MERGED
    elif obj.get("closed_at"):
        pr_state = schema.PR_STATE_CLOSED
    else:
        pr_state = schema.PR_STATE_OPEN

    origin = str(obj.get("origin") or "").strip().lower()
    trigger_kind = LEGACY_ORIGIN_TO_TRIGGER.get(origin, schema.TRIGGER_PR)
    raw_risk = str(obj.get("risk_level") or "").strip().lower()
    risk_level = raw_risk if raw_risk in schema.ALLOWED_RISK_LEVELS else ""
    cluster = str(obj.get("cluster") or "").strip()
    namespace = str(obj.get("namespace") or "").strip()
    finding_id = str(obj.get("finding_id") or "").strip()
    findings_count = 1 if finding_id else 0
    findings_fixed = 1 if (finding_id and status == schema.STATUS_VERIFIED) else 0
    seed = f"{url or repo}|{number}|{kind}"
    run_id = f"legacy-postmerge-{schema.sha256_hex(seed)[:schema.DIGEST_PREFIX_LEN]}"
    detail = str(obj.get("outcome_detail") or outcome or "Legacy post-merge record").strip()
    return {
        "schema": schema.OUTCOME_SCHEMA,
        "run_id": run_id,
        "timestamp": timestamp,
        "capability": kind,
        "capability_kind": "transformer",
        "criteria_revision": "",
        "trigger_kind": trigger_kind,
        "trigger_id": str(obj.get("task_id") or ""),
        "scope": {
            "clusters": [cluster] if cluster else [],
            "namespaces": [namespace] if namespace else [],
            "repo": repo,
        },
        "status": status,
        "command_receipts": [],
        "evidence_refs": [url] if url else [],
        "finding_ids": [finding_id] if finding_id else [],
        "token_usage": {"input_tokens": 0, "output_tokens": 0, "model": "", "cost_usd": 0.0},
        "latency_ms": 0,
        "time_to_triage_s": None,
        "pr": {
            "forge": "",
            "repo": repo,
            "number": number,
            "url": url,
            "state": pr_state,
            "edited_by_human": bool(obj.get("human_edited")),
            "risk_level": risk_level,
        },
        "impact": {
            "modeled_monthly_usd": 0.0,
            "verified_monthly_usd": 0.0,
            "findings_count": findings_count,
            "findings_fixed": findings_fixed,
            "incidents_avoided": 0,
            "unit_notes": "Imported from legacy post_merge record.",
        },
        "verdict_summary": detail[: schema.MAX_TEXT_LEN],
    }


def convert_legacy_object(obj: Any) -> dict[str, Any] | None:
    """Convert a legacy JSON object to ``kube-agents.outcome/v1``, or ``None`` if unrecognized."""
    if not isinstance(obj, dict):
        raise schema.ValidationError("legacy record must be a JSON object")
    if obj.get("schema") == schema.OUTCOME_SCHEMA:
        return obj
    if "audit_id" in obj and AUDIT_MARKER_KEYS.intersection(obj.keys()):
        return _convert_audit_envelope(obj)
    has_pr_ident = bool(obj.get("url")) or (bool(obj.get("repo")) and obj.get("number") is not None)
    if has_pr_ident and POST_MERGE_MARKER_KEYS.intersection(obj.keys()):
        return _convert_post_merge_record(obj)
    return None


def import_legacy_directory(
    store: OutcomeStore,
    source_dir: str | Path,
    *,
    jsonl_path: str | Path | None = None,
) -> dict[str, Any]:
    """Read-only import of legacy audit and post-merge JSON/JSONL files."""
    root = Path(source_dir)
    if not root.exists() or not root.is_dir():
        raise schema.ValidationError(f"source-dir does not exist or is not a directory: {source_dir}")
    resolved_root = root.resolve()
    stats: dict[str, Any] = {
        "source_dir": str(root),
        "files_scanned": 0,
        "files_corrupt": 0,
        "files_ignored": 0,
        "records_inserted": 0,
        "records_updated": 0,
        "records_unchanged": 0,
        "records_corrupt": 0,
        "records_skipped": 0,
    }

    def _ingest_one(item: Any) -> None:
        try:
            converted = convert_legacy_object(item)
        except (schema.ValidationError, ValueError, TypeError):
            stats["records_corrupt"] += 1
            return
        if converted is None:
            stats["records_skipped"] += 1
            return
        try:
            result = store.record(converted, jsonl_path=jsonl_path)
        except (schema.ValidationError, ValueError, TypeError):
            stats["records_corrupt"] += 1
            return
        action = result["action"]
        if action == ACTION_INSERTED:
            stats["records_inserted"] += 1
        elif action == ACTION_UPDATED:
            stats["records_updated"] += 1
        else:
            stats["records_unchanged"] += 1

    for path in sorted(root.rglob("*")):
        if path.is_dir():
            continue
        if path.is_symlink():
            try:
                if not path.resolve().is_relative_to(resolved_root):
                    stats["files_ignored"] += 1
                    continue
            except OSError:
                stats["files_ignored"] += 1
                continue
        rel_parts = path.relative_to(root).parts[:-1]
        if any(part in LEGACY_INTERNAL_DIRS for part in rel_parts):
            stats["files_ignored"] += 1
            continue
        suffix = path.suffix.lower()
        if suffix not in {JSON_SUFFIX, JSONL_SUFFIX}:
            stats["files_ignored"] += 1
            continue
        try:
            if path.stat().st_size > MAX_LEGACY_FILE_BYTES:
                stats["files_corrupt"] += 1
                continue
            raw_text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            stats["files_corrupt"] += 1
            continue
        stats["files_scanned"] += 1
        if suffix == JSON_SUFFIX:
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError:
                stats["files_corrupt"] += 1
                continue
            if isinstance(parsed, list):
                for item in parsed:
                    _ingest_one(item)
            elif isinstance(parsed, dict):
                _ingest_one(parsed)
            else:
                stats["files_corrupt"] += 1
        else:
            for line in raw_text.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed_line = json.loads(stripped)
                except json.JSONDecodeError:
                    stats["records_corrupt"] += 1
                    continue
                _ingest_one(parsed_line)
    return stats
