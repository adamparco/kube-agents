"""SQLite WAL-backed outcome store with covering indexes and JSONL mirroring.

Every core read query executes against an explicit index so SQLite never falls
back to a full table scan. Also provides read-only idempotent import of legacy
``audit_report_store`` envelopes and ``post_merge_records`` JSON/JSONL exports.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..receipts import expand_receipt_bundles
from . import evidence, proposals, schema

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
DEFAULT_EVIDENCE_PER_CAP_LIMIT = 10
DEFAULT_EVIDENCE_MAX_RUNS = 50
MAX_ROLLUP_INT = 1 << 62
PERCENTILE_95 = 0.95
ALLOWED_CHECKPOINT_MODES = frozenset({"PASSIVE", "FULL", "RESTART", "TRUNCATE"})
SHARED_DB_ENV = "AGENTIC_SHARED_DB"
ISOLATE_DBS_ENV = "AGENTIC_ISOLATE_DBS"
SESSION_KV_DB_FILENAME = "session_kv.db"
LEDGER_DB_FILENAME = "outcome_ledger.db"
SQLITE_JOURNAL_MODE_ENV = "SQLITE_JOURNAL_MODE"
DEFAULT_JOURNAL_MODE = "WAL"
ALLOWED_JOURNAL_MODES = frozenset({"WAL", "DELETE", "TRUNCATE", "PERSIST", "MEMORY", "OFF"})
META_KEY_LEGACY_MIGRATED = "legacy_ledger_migrated"
META_KEY_PRUNED_CUTOFF = "pruned_cutoff_iso"
META_KEY_REFS_BACKFILLED = "run_refs_backfilled_v3"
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

CREATE_PRUNED_TOMBSTONES_SQL = """
CREATE TABLE IF NOT EXISTS pruned_run_tombstones (
    run_id TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    capability TEXT NOT NULL,
    capability_kind TEXT NOT NULL,
    trigger_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    pr_state TEXT NOT NULL,
    pr_edited_by_human INTEGER NOT NULL,
    is_pr_review INTEGER NOT NULL,
    findings_count INTEGER NOT NULL,
    findings_fixed INTEGER NOT NULL,
    incidents_triaged INTEGER NOT NULL,
    incidents_avoided INTEGER NOT NULL,
    modeled_monthly_usd REAL NOT NULL,
    verified_monthly_usd REAL NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    token_cost_usd REAL NOT NULL,
    runs_with_cost INTEGER NOT NULL,
    pr_repo TEXT NOT NULL DEFAULT '',
    pr_number INTEGER,
    session_id TEXT NOT NULL DEFAULT '',
    pruned_at TEXT NOT NULL
)
"""

CREATE_MIGRATION_META_SQL = """
CREATE TABLE IF NOT EXISTS migration_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

CREATE_OUTCOME_RUN_PRS_SQL = """
CREATE TABLE IF NOT EXISTS outcome_run_prs (
    run_id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    FOREIGN KEY (run_id) REFERENCES outcome_runs(run_id) ON DELETE CASCADE
)
"""

CREATE_OUTCOME_RUN_SESSIONS_SQL = """
CREATE TABLE IF NOT EXISTS outcome_run_sessions (
    run_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES outcome_runs(run_id) ON DELETE CASCADE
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
    """
    CREATE INDEX IF NOT EXISTS idx_daily_rollups_cap_day ON outcome_daily_rollups (
        capability, day
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pruned_tombstones_pr ON pruned_run_tombstones (
        pr_repo, pr_number, run_id
    ) WHERE pr_repo != '' AND pr_number IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pruned_tombstones_session ON pruned_run_tombstones (
        session_id, run_id
    ) WHERE session_id != ''
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pruned_tombstones_day ON pruned_run_tombstones (
        day
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outcome_run_prs_repo_num ON outcome_run_prs (
        repo, pr_number, run_id
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outcome_run_sessions_sid ON outcome_run_sessions (
        session_id, run_id
    )
    """,
)

SELECT_BY_RUN_ID_SQL = "SELECT record_json FROM outcome_runs WHERE run_id = ?"
SELECT_TOMBSTONE_BY_RUN_ID_SQL = "SELECT * FROM pruned_run_tombstones WHERE run_id = ?"
SELECT_TOMBSTONES_BY_PR_SQL = """
SELECT * FROM pruned_run_tombstones
WHERE pr_repo != '' AND pr_number IS NOT NULL AND pr_repo = ? AND pr_number = ?
ORDER BY run_id ASC
"""
SELECT_TOMBSTONES_BY_SESSION_SQL = """
SELECT * FROM pruned_run_tombstones
WHERE session_id != '' AND session_id = ?
ORDER BY run_id ASC
"""
SELECT_RUN_IDS_BY_PR_SQL = """
SELECT run_id FROM outcome_run_prs
WHERE repo = ? AND pr_number = ?
ORDER BY run_id ASC
"""
SELECT_RUN_IDS_BY_SESSION_SQL = """
SELECT run_id FROM outcome_run_sessions
WHERE session_id = ?
ORDER BY run_id ASC
"""
SELECT_RECENT_RUN_IDS_BY_CAP_WINDOW_SQL = """
SELECT run_id, timestamp, capability, status
FROM outcome_runs
WHERE capability = ? AND timestamp >= ? AND timestamp <= ?
ORDER BY timestamp DESC, run_id ASC
LIMIT ?
"""
SELECT_META_SQL = "SELECT value FROM migration_meta WHERE key = ?"
UPSERT_META_SQL = """
INSERT INTO migration_meta (key, value, updated_at)
VALUES (?, ?, ?)
ON CONFLICT(key) DO UPDATE SET
    value = excluded.value,
    updated_at = excluded.updated_at
"""
DELETE_RUN_PR_SQL = "DELETE FROM outcome_run_prs WHERE run_id = ?"
UPSERT_RUN_PR_SQL = """
INSERT INTO outcome_run_prs (run_id, repo, pr_number)
VALUES (?, ?, ?)
ON CONFLICT(run_id) DO UPDATE SET
    repo = excluded.repo,
    pr_number = excluded.pr_number
"""
DELETE_RUN_SESSION_SQL = "DELETE FROM outcome_run_sessions WHERE run_id = ?"
UPSERT_RUN_SESSION_SQL = """
INSERT INTO outcome_run_sessions (run_id, session_id)
VALUES (?, ?)
ON CONFLICT(run_id) DO UPDATE SET
    session_id = excluded.session_id
"""
SELECT_ROLLUP_ROW_SQL = """
SELECT
    runs_count, findings_total, findings_fixed, incidents_triaged,
    incidents_avoided, modeled_monthly_usd, verified_monthly_usd,
    input_tokens, output_tokens, token_cost_usd, runs_with_cost
FROM outcome_daily_rollups
WHERE day = ? AND capability = ? AND capability_kind = ? AND trigger_kind = ?
  AND status = ? AND pr_state = ? AND pr_edited_by_human = ? AND is_pr_review = ?
"""
UPSERT_TOMBSTONE_SQL = """
INSERT INTO pruned_run_tombstones (
    run_id, day, capability, capability_kind, trigger_kind, status,
    pr_state, pr_edited_by_human, is_pr_review,
    findings_count, findings_fixed, incidents_triaged, incidents_avoided,
    modeled_monthly_usd, verified_monthly_usd,
    input_tokens, output_tokens, token_cost_usd, runs_with_cost,
    pr_repo, pr_number, session_id, pruned_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(run_id) DO UPDATE SET
    day = excluded.day,
    capability = excluded.capability,
    capability_kind = excluded.capability_kind,
    trigger_kind = excluded.trigger_kind,
    status = excluded.status,
    pr_state = excluded.pr_state,
    pr_edited_by_human = excluded.pr_edited_by_human,
    is_pr_review = excluded.is_pr_review,
    findings_count = excluded.findings_count,
    findings_fixed = excluded.findings_fixed,
    incidents_triaged = excluded.incidents_triaged,
    incidents_avoided = excluded.incidents_avoided,
    modeled_monthly_usd = excluded.modeled_monthly_usd,
    verified_monthly_usd = excluded.verified_monthly_usd,
    input_tokens = excluded.input_tokens,
    output_tokens = excluded.output_tokens,
    token_cost_usd = excluded.token_cost_usd,
    runs_with_cost = excluded.runs_with_cost,
    pr_repo = excluded.pr_repo,
    pr_number = excluded.pr_number,
    session_id = excluded.session_id,
    pruned_at = excluded.pruned_at
"""
SELECT_PRUNE_CANDIDATES_SQL = """
SELECT
    r.run_id,
    substr(r.timestamp, 1, 10) AS day,
    r.capability,
    r.capability_kind,
    r.trigger_kind,
    r.status,
    r.pr_state,
    r.pr_edited_by_human,
    CASE WHEN r.trigger_kind = 'pr' AND substr(r.run_id, 1, 17) != 'legacy-postmerge-' THEN 1 ELSE 0 END AS is_pr_review,
    r.findings_count,
    r.findings_fixed,
    CASE WHEN r.trigger_kind = 'event' OR r.capability_kind = 'responder' OR r.time_to_triage_s IS NOT NULL THEN 1 ELSE 0 END AS incidents_triaged,
    r.incidents_avoided,
    r.modeled_monthly_usd,
    r.verified_monthly_usd,
    r.input_tokens,
    r.output_tokens,
    r.token_cost_usd,
    CASE WHEN r.token_cost_usd > 0 THEN 1 ELSE 0 END AS runs_with_cost,
    COALESCE(p.repo, '') AS pr_repo,
    p.pr_number AS pr_number,
    COALESCE(s.session_id, '') AS session_id
FROM outcome_runs AS r
LEFT JOIN outcome_run_prs AS p ON p.run_id = r.run_id
LEFT JOIN outcome_run_sessions AS s ON s.run_id = r.run_id
WHERE r.timestamp < ?
ORDER BY r.timestamp ASC
LIMIT ?
"""
DELETE_RUN_BY_ID_SQL = "DELETE FROM outcome_runs WHERE run_id = ?"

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

COUNT_WINDOW_RUNS_SQL = "SELECT COUNT(*) FROM outcome_runs WHERE timestamp BETWEEN ? AND ?"
COUNT_WINDOW_ROLLUPS_SQL = "SELECT SUM(runs_count) FROM outcome_daily_rollups WHERE day BETWEEN ? AND ?"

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
    SUM(CASE WHEN status = 'verified' AND (pr_state IS NULL OR pr_state NOT IN ('closed', 'open')) THEN verified_monthly_usd ELSE 0.0 END) AS verified_monthly_usd,
    SUM(token_cost_usd) AS token_cost_usd,
    SUM(CASE WHEN token_cost_usd > 0 THEN 1 ELSE 0 END) AS runs_with_cost,
    SUM(CASE WHEN time_to_triage_s IS NOT NULL THEN 1 ELSE 0 END) AS triage_count
FROM outcome_runs
WHERE timestamp >= ? AND timestamp <= ?
GROUP BY capability, status, pr_state, pr_edited_by_human, is_pr_review
"""

SELECT_AGGREGATE_RUNS_BY_CAP_SQL = """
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
    SUM(CASE WHEN status = 'verified' AND (pr_state IS NULL OR pr_state NOT IN ('closed', 'open')) THEN verified_monthly_usd ELSE 0.0 END) AS verified_monthly_usd,
    SUM(token_cost_usd) AS token_cost_usd,
    SUM(CASE WHEN token_cost_usd > 0 THEN 1 ELSE 0 END) AS runs_with_cost,
    SUM(CASE WHEN time_to_triage_s IS NOT NULL THEN 1 ELSE 0 END) AS triage_count
FROM outcome_runs
WHERE capability = ? AND timestamp >= ? AND timestamp <= ?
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
    SUM(CASE WHEN status = 'verified' AND (pr_state IS NULL OR pr_state NOT IN ('closed', 'open')) THEN verified_monthly_usd ELSE 0.0 END) AS verified_monthly_usd,
    SUM(token_cost_usd) AS token_cost_usd,
    SUM(runs_with_cost) AS runs_with_cost
FROM outcome_daily_rollups
WHERE day >= ? AND day <= ?
GROUP BY capability, status, pr_state, pr_edited_by_human, is_pr_review
"""

SELECT_AGGREGATE_ROLLUPS_BY_CAP_SQL = """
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
    SUM(CASE WHEN status = 'verified' AND (pr_state IS NULL OR pr_state NOT IN ('closed', 'open')) THEN verified_monthly_usd ELSE 0.0 END) AS verified_monthly_usd,
    SUM(token_cost_usd) AS token_cost_usd,
    SUM(runs_with_cost) AS runs_with_cost
FROM outcome_daily_rollups
WHERE capability = ? AND day >= ? AND day <= ?
GROUP BY capability, status, pr_state, pr_edited_by_human, is_pr_review
"""

SELECT_TRIAGE_COUNTS_BY_CAP_SQL = """
SELECT capability, COUNT(*) AS cnt
FROM outcome_runs
WHERE timestamp >= ? AND timestamp <= ? AND time_to_triage_s IS NOT NULL
GROUP BY capability
"""

SELECT_TRIAGE_COUNT_FOR_CAP_SQL = """
SELECT COUNT(*) AS cnt
FROM outcome_runs
WHERE capability = ? AND timestamp >= ? AND timestamp <= ? AND time_to_triage_s IS NOT NULL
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
    ("get_tombstone", SELECT_TOMBSTONE_BY_RUN_ID_SQL, ("run-1",)),
    ("tombstones_by_pr", SELECT_TOMBSTONES_BY_PR_SQL, ("acme/gitops", 42)),
    ("tombstones_by_session", SELECT_TOMBSTONES_BY_SESSION_SQL, ("sess-1",)),
    ("runs_by_pr", SELECT_RUN_IDS_BY_PR_SQL, ("acme/gitops", 42)),
    ("runs_by_session", SELECT_RUN_IDS_BY_SESSION_SQL, ("sess-1",)),
    ("aggregate_runs_by_cap", SELECT_AGGREGATE_RUNS_BY_CAP_SQL, ("audit-a", "2026-01-01T00:00:00Z", "2026-12-31T23:59:59Z")),
    ("aggregate_rollups_by_cap", SELECT_AGGREGATE_ROLLUPS_BY_CAP_SQL, ("audit-a", "2026-01-01", "2026-12-31")),
    ("recent_runs_by_cap_window", SELECT_RECENT_RUN_IDS_BY_CAP_WINDOW_SQL, ("audit-a", "2026-01-01T00:00:00Z", "2026-12-31T23:59:59Z", 10)),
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


def resolve_ledger_db_path(db_path: str | Path) -> Path:
    """Return the SQLite path for the outcome ledger (sibling DB when isolated).

    Matches ``agentic.runtime_bridge.resolve_ledger_db_path``: redirects
    ``session_kv.db`` to sibling ``outcome_ledger.db`` unless
    ``AGENTIC_SHARED_DB=1`` or ``AGENTIC_ISOLATE_DBS=0``.
    """
    base = Path(db_path).resolve()
    if os.environ.get(SHARED_DB_ENV, "").strip() == "1":
        return base
    if os.environ.get(ISOLATE_DBS_ENV, "1").strip() == "0":
        return base
    if base.name == SESSION_KV_DB_FILENAME:
        return base.parent / LEDGER_DB_FILENAME
    return base


def resolve_journal_mode() -> str:
    """Return the validated SQLite journal mode from ``SQLITE_JOURNAL_MODE``."""
    raw = os.environ.get(SQLITE_JOURNAL_MODE_ENV, "").strip().upper()
    if not raw:
        return DEFAULT_JOURNAL_MODE
    if raw not in ALLOWED_JOURNAL_MODES:
        raise schema.ValidationError(
            f"{SQLITE_JOURNAL_MODE_ENV} must be one of {sorted(ALLOWED_JOURNAL_MODES)}, got {raw!r}"
        )
    return raw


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
    is_pr_review = 1 if schema.is_pr_review(trigger_kind, run_id) else 0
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


def _tombstone_rollup_parts(
    row: sqlite3.Row,
) -> tuple[tuple[Any, ...], tuple[int | float, ...]]:
    key = (
        str(row["day"]),
        str(row["capability"]),
        str(row["capability_kind"]),
        str(row["trigger_kind"]),
        str(row["status"]),
        str(row["pr_state"]),
        int(row["pr_edited_by_human"]),
        int(row["is_pr_review"]),
    )
    metrics: tuple[int | float, ...] = (
        1,
        int(row["findings_count"]),
        int(row["findings_fixed"]),
        int(row["incidents_triaged"]),
        int(row["incidents_avoided"]),
        float(row["modeled_monthly_usd"]),
        float(row["verified_monthly_usd"]),
        int(row["input_tokens"]),
        int(row["output_tokens"]),
        float(row["token_cost_usd"]),
        int(row["runs_with_cost"]),
    )
    return key, metrics


def _upsert_tombstone_from_parts(
    conn: sqlite3.Connection,
    run_id: str,
    key: tuple[Any, ...],
    metrics: tuple[int | float, ...],
    pr_repo: str,
    pr_number: int | None,
    session_id: str,
    pruned_at: str,
) -> None:
    conn.execute(
        UPSERT_TOMBSTONE_SQL,
        (
            run_id,
            key[0],
            key[1],
            key[2],
            key[3],
            key[4],
            key[5],
            int(key[6]),
            int(key[7]),
            int(metrics[1]),
            int(metrics[2]),
            int(metrics[3]),
            int(metrics[4]),
            float(metrics[5]),
            float(metrics[6]),
            int(metrics[7]),
            int(metrics[8]),
            float(metrics[9]),
            int(metrics[10]),
            pr_repo,
            pr_number,
            session_id,
            pruned_at,
        ),
    )


_ROLLUP_FLOAT_INDICES = frozenset({5, 6, 9})


def _check_rollup_delta_safe(
    conn: sqlite3.Connection,
    key: tuple[Any, ...],
    delta: tuple[int | float, ...],
) -> None:
    for idx, val in enumerate(delta):
        if idx in _ROLLUP_FLOAT_INDICES:
            if not math.isfinite(float(val)):
                raise schema.ValidationError("rollup USD delta must be finite")
        elif abs(int(val)) > MAX_ROLLUP_INT:
            raise schema.ValidationError("rollup integer delta exceeds safe bounds")
    existing = conn.execute(SELECT_ROLLUP_ROW_SQL, key).fetchone()
    if existing is None:
        for idx in _ROLLUP_FLOAT_INDICES:
            if abs(float(delta[idx])) > schema.MAX_USD_ROLLUP:
                raise schema.ValidationError("rollup USD sum exceeds safe maximum")
        return
    for idx, dval in enumerate(delta):
        cur = existing[idx]
        if idx in _ROLLUP_FLOAT_INDICES:
            cur_f = float(cur)
            if not math.isfinite(cur_f):
                raise schema.ValidationError("existing rollup row contains non-finite USD value")
            total_f = cur_f + float(dval)
            if not math.isfinite(total_f) or abs(total_f) > schema.MAX_USD_ROLLUP:
                raise schema.ValidationError("rollup USD sum overflowed safe bounds")
        else:
            total_i = int(cur) + int(dval)
            if abs(total_i) > MAX_ROLLUP_INT:
                raise schema.ValidationError("rollup integer sum overflowed safe bounds")


def _apply_rollup_key_delta(
    conn: sqlite3.Connection,
    old_key: tuple[Any, ...] | None,
    old_metrics: tuple[int | float, ...] | None,
    new_key: tuple[Any, ...],
    new_metrics: tuple[int | float, ...],
) -> None:
    if old_key is None or old_metrics is None:
        _check_rollup_delta_safe(conn, new_key, new_metrics)
        conn.execute(UPSERT_ROLLUP_DELTA_SQL, (*new_key, *new_metrics))
        return
    if old_key == new_key:
        delta = tuple(n - o for n, o in zip(new_metrics, old_metrics))
        if any(val != 0 for val in delta):
            _check_rollup_delta_safe(conn, new_key, delta)
            conn.execute(UPSERT_ROLLUP_DELTA_SQL, (*new_key, *delta))
        return
    neg_old = tuple(-o for o in old_metrics)
    _check_rollup_delta_safe(conn, old_key, neg_old)
    _check_rollup_delta_safe(conn, new_key, new_metrics)
    conn.execute(UPSERT_ROLLUP_DELTA_SQL, (*old_key, *neg_old))
    conn.execute(DELETE_EMPTY_ROLLUP_SQL, old_key)
    conn.execute(UPSERT_ROLLUP_DELTA_SQL, (*new_key, *new_metrics))


def _apply_rollup_update(
    conn: sqlite3.Connection,
    old_rec: dict[str, Any] | None,
    new_rec: dict[str, Any],
) -> None:
    new_key, new_metrics = _rollup_parts(new_rec)
    if old_rec is None:
        _apply_rollup_key_delta(conn, None, None, new_key, new_metrics)
        return
    old_key, old_metrics = _rollup_parts(old_rec)
    _apply_rollup_key_delta(conn, old_key, old_metrics, new_key, new_metrics)


def _sync_run_refs(conn: sqlite3.Connection, normalized: dict[str, Any]) -> None:
    run_id = str(normalized["run_id"])
    conn.execute(DELETE_RUN_PR_SQL, (run_id,))
    conn.execute(proposals.DELETE_REFS_SQL, (run_id,))
    pr = normalized["pr"]
    if (
        pr["repo"]
        and pr["number"] is not None
        and pr["state"] != schema.PR_STATE_NONE
        and not schema.is_pr_review(str(normalized["trigger_kind"]), run_id)
    ):
        conn.execute(UPSERT_RUN_PR_SQL, (run_id, str(pr["repo"]), int(pr["number"])))
        proposals.index_refs(conn, run_id, normalized)
    conn.execute(DELETE_RUN_SESSION_SQL, (run_id,))
    session_id = str(normalized.get("session_id") or "").strip()
    if session_id:
        conn.execute(UPSERT_RUN_SESSION_SQL, (run_id, session_id))


def _merge_tombstone_defaults(tombstone: sqlite3.Row, raw: dict[str, Any]) -> dict[str, Any]:
    merged = dict(raw)
    impact_defaults = {
        "modeled_monthly_usd": float(tombstone["modeled_monthly_usd"]),
        "verified_monthly_usd": float(tombstone["verified_monthly_usd"]),
        "findings_count": int(tombstone["findings_count"]),
        "findings_fixed": int(tombstone["findings_fixed"]),
        "incidents_avoided": int(tombstone["incidents_avoided"]),
        "unit_notes": "",
    }
    raw_impact = raw.get("impact")
    if isinstance(raw_impact, dict):
        combined_impact = dict(impact_defaults)
        combined_impact.update(raw_impact)
        merged["impact"] = combined_impact
    elif raw_impact is None:
        merged["impact"] = impact_defaults

    usage_defaults = {
        "input_tokens": int(tombstone["input_tokens"]),
        "output_tokens": int(tombstone["output_tokens"]),
        "model": "",
        "cost_usd": float(tombstone["token_cost_usd"]),
    }
    raw_usage = raw.get("token_usage")
    if isinstance(raw_usage, dict):
        combined_usage = dict(usage_defaults)
        combined_usage.update(raw_usage)
        merged["token_usage"] = combined_usage
    elif raw_usage is None:
        merged["token_usage"] = usage_defaults

    pr_defaults = {
        "forge": "",
        "repo": str(tombstone["pr_repo"] or ""),
        "number": tombstone["pr_number"],
        "url": "",
        "state": str(tombstone["pr_state"]),
        "edited_by_human": bool(tombstone["pr_edited_by_human"]),
        "risk_level": "",
    }
    raw_pr = raw.get("pr")
    if isinstance(raw_pr, dict):
        combined_pr = dict(pr_defaults)
        combined_pr.update(raw_pr)
        merged["pr"] = combined_pr
    elif raw_pr is None:
        merged["pr"] = pr_defaults
    if "session_id" not in raw and tombstone["session_id"]:
        merged["session_id"] = str(tombstone["session_id"])
    return merged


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
        """Create parent directory, configure journal mode, and initialize schema."""
        mode = resolve_journal_mode()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._get_conn()
            conn.execute(f"PRAGMA journal_mode={mode}")
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(CREATE_OUTCOME_RUNS_SQL)
                conn.execute(CREATE_RUN_FINDINGS_SQL)
                conn.execute(CREATE_DAILY_ROLLUPS_SQL)
                conn.execute(CREATE_PRUNED_TOMBSTONES_SQL)
                conn.execute(CREATE_MIGRATION_META_SQL)
                conn.execute(CREATE_OUTCOME_RUN_PRS_SQL)
                conn.execute(proposals.CREATE_REFS_SQL)
                conn.execute(proposals.CREATE_IDENTITY_INDEX_SQL)
                conn.execute(CREATE_OUTCOME_RUN_SESSIONS_SQL)
                for stmt in CREATE_INDEX_STATEMENTS:
                    conn.execute(stmt)
                has_run = conn.execute("SELECT 1 FROM outcome_runs LIMIT 1").fetchone()
                has_rollup = conn.execute(
                    "SELECT 1 FROM outcome_daily_rollups LIMIT 1"
                ).fetchone()
                if has_rollup is None and has_run is not None:
                    conn.execute(BACKFILL_ROLLUPS_SQL)
                refs_done = conn.execute(SELECT_META_SQL, (META_KEY_REFS_BACKFILLED,)).fetchone()
                if refs_done is None:
                    if has_run is not None:
                        _backfill_run_refs(conn)
                    conn.execute(
                        UPSERT_META_SQL,
                        (META_KEY_REFS_BACKFILLED, "1", schema.utc_now_iso()),
                    )
                cutoff_row = conn.execute(SELECT_META_SQL, (META_KEY_PRUNED_CUTOFF,)).fetchone()
                if cutoff_row and cutoff_row["value"]:
                    cutoff_val = str(cutoff_row["value"])
                    if self._last_prune_cutoff_iso is None or cutoff_val > self._last_prune_cutoff_iso:
                        self._last_prune_cutoff_iso = cutoff_val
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
        allow_verified: bool = True,
        untrusted: bool = False,
    ) -> dict[str, Any]:
        """Validate and idempotently upsert an outcome record by ``run_id``.

        When ``untrusted=True`` (or ``allow_verified=False``), payloads setting
        ``status == 'verified'`` or ``impact.verified_monthly_usd > 0`` are
        rejected. Untrusted callers also cannot overwrite an existing run with a
        conflicting status, modified ``command_receipts``, or a different
        ``session_id``, nor mutate an already-verified or pruned run.
        """
        if not isinstance(raw, dict):
            raise schema.ValidationError("outcome record must be a JSON object")
        run_id = schema.validate_run_id(raw.get("run_id"))
        # Expand before merging prior receipts, so replaying a run is idempotent
        # and untrusted updates still go through the existing immutability check.
        try:
            raw = expand_receipt_bundles(raw)
        except ValueError as exc:
            raise schema.ValidationError(str(exc)) from exc
        effective_allow_verified = False if untrusted else bool(allow_verified)
        mirror = Path(jsonl_path) if jsonl_path is not None else None
        if mirror is not None:
            mirror.parent.mkdir(parents=True, exist_ok=True)

        should_prune = False
        with self._lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing_row = conn.execute(SELECT_BY_RUN_ID_SQL, (run_id,)).fetchone()
                tombstone_row = (
                    None
                    if existing_row is not None
                    else conn.execute(SELECT_TOMBSTONE_BY_RUN_ID_SQL, (run_id,)).fetchone()
                )
                now_iso = schema.utc_now_iso()

                if existing_row is not None:
                    existing_canonical = str(existing_row["record_json"])
                    existing_obj = json.loads(existing_canonical)
                    candidate_raw = schema.merge_lifecycle_update(existing_obj, raw)
                    normalized = schema.validate_and_normalize_outcome(candidate_raw)
                    _enforce_record_policy(
                        run_id,
                        normalized,
                        allow_verified=effective_allow_verified,
                        untrusted=untrusted,
                        existing_status=str(existing_obj["status"]),
                        existing_verified=float(existing_obj["impact"]["verified_monthly_usd"]),
                        existing_receipts=existing_obj["command_receipts"],
                        existing_session_id=str(existing_obj.get("session_id") or ""),
                    )
                    encoded = schema.canonical_json(normalized)
                    if existing_canonical == encoded:
                        conn.execute("COMMIT")
                        return {"run_id": run_id, "action": ACTION_UNCHANGED, "record": normalized}
                    action = ACTION_UPDATED
                    _write_live_run(conn, normalized, encoded, now_iso)
                    _apply_rollup_update(conn, existing_obj, normalized)
                elif tombstone_row is not None:
                    candidate_raw = _merge_tombstone_defaults(tombstone_row, raw)
                    normalized = schema.validate_and_normalize_outcome(candidate_raw)
                    _enforce_record_policy(
                        run_id,
                        normalized,
                        allow_verified=effective_allow_verified,
                        untrusted=untrusted,
                        existing_status=str(tombstone_row["status"]),
                        existing_verified=float(tombstone_row["verified_monthly_usd"]),
                        existing_receipts=None,
                        existing_session_id=str(tombstone_row["session_id"] or ""),
                    )
                    old_key, old_metrics = _tombstone_rollup_parts(tombstone_row)
                    new_key, new_metrics = _rollup_parts(normalized)
                    if old_key == new_key and old_metrics == new_metrics:
                        conn.execute("COMMIT")
                        return {"run_id": run_id, "action": ACTION_UNCHANGED, "record": normalized}
                    if untrusted:
                        raise schema.ValidationError(
                            f"untrusted caller cannot modify pruned run {run_id!r}"
                        )
                    encoded = schema.canonical_json(normalized)
                    action = ACTION_UPDATED
                    _apply_rollup_key_delta(conn, old_key, old_metrics, new_key, new_metrics)
                    pr = normalized["pr"]
                    pr_repo = str(pr["repo"] or tombstone_row["pr_repo"] or "")
                    pr_number = pr["number"] if pr["number"] is not None else tombstone_row["pr_number"]
                    session_id = str(normalized.get("session_id") or tombstone_row["session_id"] or "")
                    _upsert_tombstone_from_parts(
                        conn,
                        run_id,
                        new_key,
                        new_metrics,
                        pr_repo,
                        pr_number,
                        session_id,
                        str(tombstone_row["pruned_at"]),
                    )
                else:
                    normalized = schema.validate_and_normalize_outcome(raw)
                    _enforce_record_policy(
                        run_id,
                        normalized,
                        allow_verified=effective_allow_verified,
                        untrusted=untrusted,
                        existing_status=None,
                        existing_verified=0.0,
                        existing_receipts=None,
                        existing_session_id="",
                    )
                    encoded = schema.canonical_json(normalized)
                    action = ACTION_INSERTED
                    _write_live_run(conn, normalized, encoded, now_iso)
                    _apply_rollup_update(conn, None, normalized)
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

    record_run = record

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
        has_tombstone = conn.execute(
            "SELECT 1 FROM pruned_run_tombstones WHERE day >= ? AND day <= ? LIMIT 1",
            (start_day, end_day),
        ).fetchone()
        if has_tombstone is not None:
            return True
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

    def aggregate_window(
        self,
        start_iso: str,
        end_iso: str,
        *,
        capability: str | None = None,
    ) -> dict[str, Any]:
        """Aggregate metrics over ``[start_iso, end_iso]`` via SQL ``GROUP BY``.

        Uses ``outcome_runs`` directly for exact timestamp semantics on unpruned
        windows ``<= 90d`` and switches to ``outcome_daily_rollups`` for longer
        or partially pruned windows.
        """
        with self._lock:
            conn = self._get_conn()
            conn.execute("BEGIN DEFERRED")
            try:
                use_rollups = self._should_use_rollups(conn, start_iso, end_iso)
                if use_rollups:
                    if capability is not None:
                        raw_rows = conn.execute(
                            SELECT_AGGREGATE_ROLLUPS_BY_CAP_SQL,
                            (capability, start_iso[:10], end_iso[:10]),
                        ).fetchall()
                    else:
                        raw_rows = conn.execute(
                            SELECT_AGGREGATE_ROLLUPS_SQL, (start_iso[:10], end_iso[:10])
                        ).fetchall()
                    source = "rollups"
                else:
                    if capability is not None:
                        raw_rows = conn.execute(
                            SELECT_AGGREGATE_RUNS_BY_CAP_SQL, (capability, start_iso, end_iso)
                        ).fetchall()
                    else:
                        raw_rows = conn.execute(
                            SELECT_AGGREGATE_RUNS_SQL, (start_iso, end_iso)
                        ).fetchall()
                    source = "runs"

                groups: list[dict[str, Any]] = []
                triage_counts_by_cap: dict[str, int] = {}
                total_triage_count = 0
                for row in raw_rows:
                    modeled_val = float(row["modeled_monthly_usd"] or 0.0)
                    verified_val = float(row["verified_monthly_usd"] or 0.0)
                    cost_val = float(row["token_cost_usd"] or 0.0)
                    if not (
                        math.isfinite(modeled_val)
                        and math.isfinite(verified_val)
                        and math.isfinite(cost_val)
                    ):
                        raise schema.ValidationError("ledger contains non-finite USD rollup values")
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
                        "modeled_monthly_usd": modeled_val,
                        "verified_monthly_usd": verified_val,
                        "token_cost_usd": cost_val,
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
                    if capability is not None:
                        cnt_row = conn.execute(
                            SELECT_TRIAGE_COUNT_FOR_CAP_SQL, (capability, start_iso, end_iso)
                        ).fetchone()
                        cnt = int(cnt_row["cnt"] or 0) if cnt_row else 0
                        if cnt > 0:
                            triage_counts_by_cap[capability] = cnt
                            total_triage_count = cnt
                    else:
                        for row in conn.execute(
                            SELECT_TRIAGE_COUNTS_BY_CAP_SQL, (start_iso, end_iso)
                        ).fetchall():
                            cnt = int(row["cnt"] or 0)
                            if cnt > 0:
                                triage_counts_by_cap[str(row["capability"])] = cnt
                                total_triage_count += cnt

                if capability is not None:
                    triage_percentiles = _query_triage_percentiles(
                        conn,
                        total_triage_count,
                        SELECT_CAP_TRIAGE_AT_OFFSET_SQL,
                        (capability, start_iso, end_iso),
                    )
                    triage_by_cap = (
                        {capability: dict(triage_percentiles)} if total_triage_count > 0 else {}
                    )
                else:
                    triage_percentiles = _query_triage_percentiles(
                        conn, total_triage_count, SELECT_TRIAGE_AT_OFFSET_SQL, (start_iso, end_iso)
                    )
                    triage_by_cap = {}
                    for cap, cnt in sorted(triage_counts_by_cap.items()):
                        triage_by_cap[cap] = _query_triage_percentiles(
                            conn, cnt, SELECT_CAP_TRIAGE_AT_OFFSET_SQL, (cap, start_iso, end_iso)
                        )
                # Read the denominator and distinct PR identities from this same snapshot.
                window_runs = sum(g["runs_count"] for g in groups)
                if capability is not None:
                    if use_rollups:
                        row = conn.execute(COUNT_WINDOW_ROLLUPS_SQL, (start_iso[:10], end_iso[:10])).fetchone()
                    else:
                        row = conn.execute(COUNT_WINDOW_RUNS_SQL, (start_iso, end_iso)).fetchone()
                    window_runs = int(row[0] or 0)
                prs = proposals.summarize(conn, start_iso, end_iso, capability, use_rollups)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            return {
                "source": source,
                "window_runs": window_runs,
                "proposals": prs,
                "groups": groups,
                "triage_percentiles": triage_percentiles,
                "triage_percentiles_by_capability": triage_by_cap,
            }

    def summarize_evidence_digests(
        self,
        start_iso: str,
        end_iso: str,
        *,
        capabilities: list[str] | tuple[str, ...],
        per_capability_limit: int = DEFAULT_EVIDENCE_PER_CAP_LIMIT,
        max_runs: int = DEFAULT_EVIDENCE_MAX_RUNS,
    ) -> dict[str, Any]:
        """Collect bounded, deterministic SHA-256 content and receipt digests via index scans."""
        cap_limit = max(1, int(per_capability_limit))
        run_limit = max(1, int(max_runs))
        by_cap: dict[str, dict[str, Any]] = {}
        collected_runs: list[dict[str, Any]] = []
        truncated = False
        with self._lock:
            conn = self._get_conn()
            for cap in capabilities:
                rows = conn.execute(
                    SELECT_RECENT_RUN_IDS_BY_CAP_WINDOW_SQL,
                    (cap, start_iso, end_iso, cap_limit + 1),
                ).fetchall()
                if len(rows) > cap_limit:
                    truncated = True
                    rows = rows[:cap_limit]
                run_digests: list[str] = []
                receipt_set: set[str] = set()
                counts = evidence.receipt_counts([])
                sampled = 0
                for row in rows:
                    run_id = str(row["run_id"])
                    rec_row = conn.execute(SELECT_BY_RUN_ID_SQL, (run_id,)).fetchone()
                    if rec_row is None:
                        continue
                    raw_json = str(rec_row["record_json"] or "")
                    if raw_json == "{}" or not raw_json:
                        content_sha = schema.sha256_hex(
                            f"{run_id}|{row['timestamp']}|{cap}|{row['status']}"
                        )
                        receipt_digests: list[str] = []
                    else:
                        try:
                            rec_obj = json.loads(raw_json)
                            packet = evidence.build_evidence_packet(
                                rec_obj, generated_at=str(row["timestamp"])
                            )
                            content_sha = str(packet[evidence.CONTENT_DIGEST_KEY])
                            receipts = packet["command_receipts"]
                            receipt_digests = sorted({
                                item["stdout_sha256"] for item in receipts
                                if schema.SHA256_HEX_RE.fullmatch(item["stdout_sha256"])
                            })
                            sampled += 1
                            for key, count in packet["receipt_coverage"].items():
                                counts[key] += count
                        except (ValueError, TypeError, KeyError):
                            content_sha = schema.sha256_hex(raw_json)
                            receipt_digests = []
                    run_digests.append(f"{run_id}:{content_sha}")
                    receipt_set.update(receipt_digests)
                    collected_runs.append(
                        {
                            "run_id": run_id,
                            "capability": cap,
                            "timestamp": str(row["timestamp"]),
                            "status": str(row["status"]),
                            "run_content_sha256": content_sha,
                            "receipt_sha256s": receipt_digests,
                        }
                    )
                by_cap[cap] = {
                    "receipt_runs_sampled": sampled,
                    **counts,
                    "run_digests": sorted(run_digests),
                    "receipt_sha256s": sorted(receipt_set),
                }
        collected_runs.sort(key=lambda item: (item["timestamp"], item["run_id"]), reverse=True)
        if len(collected_runs) > run_limit:
            truncated = True
            collected_runs = collected_runs[:run_limit]
        return {
            "by_capability": by_cap,
            "runs": collected_runs,
            "truncated": truncated,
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

            pruned_at_iso = schema.normalize_timestamp(now_dt.isoformat(), "now_iso")
            while True:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    candidates = conn.execute(
                        SELECT_PRUNE_CANDIDATES_SQL, (runs_cutoff, batch_size)
                    ).fetchall()
                    if not candidates:
                        conn.execute("COMMIT")
                        break
                    tombstone_params = [
                        (
                            str(row["run_id"]),
                            str(row["day"]),
                            str(row["capability"]),
                            str(row["capability_kind"]),
                            str(row["trigger_kind"]),
                            str(row["status"]),
                            str(row["pr_state"]),
                            int(row["pr_edited_by_human"]),
                            int(row["is_pr_review"]),
                            int(row["findings_count"]),
                            int(row["findings_fixed"]),
                            int(row["incidents_triaged"]),
                            int(row["incidents_avoided"]),
                            float(row["modeled_monthly_usd"]),
                            float(row["verified_monthly_usd"]),
                            int(row["input_tokens"]),
                            int(row["output_tokens"]),
                            float(row["token_cost_usd"]),
                            int(row["runs_with_cost"]),
                            str(row["pr_repo"] or ""),
                            row["pr_number"],
                            str(row["session_id"] or ""),
                            pruned_at_iso,
                        )
                        for row in candidates
                    ]
                    conn.executemany(UPSERT_TOMBSTONE_SQL, tombstone_params)
                    conn.executemany(
                        DELETE_RUN_BY_ID_SQL,
                        [(str(row["run_id"]),) for row in candidates],
                    )
                    removed = len(candidates)
                    conn.execute(
                        UPSERT_META_SQL,
                        (
                            META_KEY_PRUNED_CUTOFF,
                            runs_cutoff
                            if (
                                self._last_prune_cutoff_iso is None
                                or runs_cutoff > self._last_prune_cutoff_iso
                            )
                            else self._last_prune_cutoff_iso,
                            pruned_at_iso,
                        ),
                    )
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

    def sync_pr_outcome(
        self,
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
        """Atomically sync a PR lifecycle transition across runs, rollups, and tombstones."""
        clean_repo = schema._require_str(repo, "repo", max_len=schema.MAX_ID_LEN, allow_empty=False)
        clean_number = schema._require_non_negative_int(pr_number, "pr_number")
        if clean_number < 1:
            raise schema.ValidationError("pr_number must be >= 1")
        clean_state = schema._require_str(
            pr_state, "pr_state", max_len=schema.MAX_ID_LEN, allow_empty=False
        ).lower()
        if clean_state not in schema.ALLOWED_PR_STATES:
            raise schema.ValidationError(
                f"pr_state must be one of {sorted(schema.ALLOWED_PR_STATES)}, got {clean_state!r}"
            )
        target_status: str | None = None
        if status is not None:
            target_status = schema._require_str(
                status, "status", max_len=schema.MAX_ID_LEN, allow_empty=False
            ).lower()
            if target_status not in schema.ALLOWED_STATUSES:
                raise schema.ValidationError(
                    f"status must be one of {sorted(schema.ALLOWED_STATUSES)}, got {target_status!r}"
                )
        norm_merged = schema.normalize_timestamp(merged_at, "merged_at") if merged_at else None
        norm_closed = schema.normalize_timestamp(closed_at, "closed_at") if closed_at else None
        norm_reverted = (
            schema.normalize_timestamp(reverted_at, "reverted_at") if reverted_at else None
        )
        if norm_reverted is not None:
            if target_status is None:
                target_status = schema.STATUS_REVERTED
            elif target_status != schema.STATUS_REVERTED:
                raise schema.ValidationError("reverted_at requires status='reverted'")
        norm_verified: float | None = None
        if verified_monthly_usd is not None:
            norm_verified = schema.validate_usd(verified_monthly_usd, "verified_monthly_usd")
        if edited_by_human is not None and not isinstance(edited_by_human, bool):
            raise schema.ValidationError("edited_by_human must be a boolean")

        updated_runs: list[str] = []
        updated_tombstones: list[str] = []
        unchanged = 0
        now_iso = schema.utc_now_iso()

        with self._lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                # The post-merge reader holds a URL while GitHub outcomes often
                # store owner/repo. Resolve only primary identities on that forge.
                aliases = proposals.github_primary_ids(conn, clean_repo, clean_number)
                live_ids = {
                    str(r["run_id"])
                    for r in conn.execute(SELECT_RUN_IDS_BY_PR_SQL, (clean_repo, clean_number))
                }
                for run_id in sorted(live_ids | aliases):
                    row = conn.execute(SELECT_BY_RUN_ID_SQL, (run_id,)).fetchone()
                    if row is None:
                        continue
                    existing_canonical = str(row["record_json"])
                    existing_obj = json.loads(existing_canonical)
                    if (
                        existing_obj["status"] == schema.STATUS_REVERTED
                        and target_status == schema.STATUS_VERIFIED
                    ):
                        raise schema.ValidationError(
                            f"cannot transition reverted run {run_id!r} back to verified"
                        )
                    updated_obj = json.loads(existing_canonical)
                    updated_obj["pr"]["state"] = clean_state
                    if edited_by_human is not None:
                        updated_obj["pr"]["edited_by_human"] = edited_by_human
                    if norm_merged is not None:
                        updated_obj["pr"]["merged_at"] = norm_merged
                    if clean_state == schema.PR_STATE_OPEN:
                        updated_obj["pr"].pop("closed_at", None)
                    elif norm_closed is not None:
                        updated_obj["pr"]["closed_at"] = norm_closed
                    if norm_reverted is not None:
                        updated_obj["pr"]["reverted_at"] = norm_reverted
                    if target_status is not None:
                        updated_obj["status"] = target_status
                    if norm_verified is not None:
                        updated_obj["impact"]["verified_monthly_usd"] = norm_verified
                    elif (
                        updated_obj["status"] == schema.STATUS_REVERTED
                        or clean_state == schema.PR_STATE_CLOSED
                    ):
                        updated_obj["impact"]["verified_monthly_usd"] = 0.0
                    normalized = schema.validate_and_normalize_outcome(updated_obj)
                    encoded = schema.canonical_json(normalized)
                    if encoded == existing_canonical:
                        unchanged += 1
                        continue
                    _write_live_run(conn, normalized, encoded, now_iso)
                    _apply_rollup_update(conn, existing_obj, normalized)
                    updated_runs.append(run_id)

                tomb_rows = {
                    str(tomb["run_id"]): tomb
                    for tomb in conn.execute(SELECT_TOMBSTONES_BY_PR_SQL, (clean_repo, clean_number))
                }
                for run_id in aliases - tomb_rows.keys():
                    tomb = conn.execute(SELECT_TOMBSTONE_BY_RUN_ID_SQL, (run_id,)).fetchone()
                    if tomb is not None:
                        tomb_rows[run_id] = tomb
                for run_id, tomb in sorted(tomb_rows.items()):
                    old_key, old_metrics = _tombstone_rollup_parts(tomb)
                    old_status = str(tomb["status"])
                    if old_status == schema.STATUS_REVERTED and target_status == schema.STATUS_VERIFIED:
                        raise schema.ValidationError(
                            f"cannot transition reverted run {run_id!r} back to verified"
                        )
                    new_status = target_status if target_status is not None else old_status
                    new_edited = (
                        (1 if edited_by_human else 0)
                        if edited_by_human is not None
                        else int(tomb["pr_edited_by_human"])
                    )
                    if norm_verified is not None:
                        new_verified = norm_verified
                    elif new_status == schema.STATUS_REVERTED or clean_state == schema.PR_STATE_CLOSED:
                        new_verified = 0.0
                    else:
                        new_verified = float(tomb["verified_monthly_usd"])
                    new_key = (
                        old_key[0],
                        old_key[1],
                        old_key[2],
                        old_key[3],
                        new_status,
                        clean_state,
                        new_edited,
                        old_key[7],
                    )
                    new_metrics = (
                        old_metrics[0],
                        old_metrics[1],
                        old_metrics[2],
                        old_metrics[3],
                        old_metrics[4],
                        old_metrics[5],
                        new_verified,
                        old_metrics[7],
                        old_metrics[8],
                        old_metrics[9],
                        old_metrics[10],
                    )
                    if new_key == old_key and new_metrics == old_metrics:
                        unchanged += 1
                        continue
                    _apply_rollup_key_delta(conn, old_key, old_metrics, new_key, new_metrics)
                    _upsert_tombstone_from_parts(
                        conn,
                        run_id,
                        new_key,
                        new_metrics,
                        str(tomb["pr_repo"] or ""),
                        tomb["pr_number"],
                        str(tomb["session_id"] or ""),
                        str(tomb["pruned_at"]),
                    )
                    updated_tombstones.append(run_id)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        matched = len(updated_runs) + len(updated_tombstones) + unchanged
        return {
            "repo": clean_repo,
            "pr_number": clean_number,
            "pr_state": clean_state,
            "matched": matched,
            "updated": len(updated_runs) + len(updated_tombstones),
            "updated_runs": updated_runs,
            "updated_tombstones": updated_tombstones,
            "unchanged": unchanged,
        }

    def update_run_token_cost(
        self,
        run_id_or_session_id: str,
        token_cost_usd: float,
        *,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Atomically reconcile ``token_usage.cost_usd`` for a ``run_id`` or ``session_id``.

        Matches ``run_id`` first; if absent, matches all runs (and pruned
        tombstones) sharing ``session_id`` and splits ``token_cost_usd`` evenly
        across them so total session spend is never double-counted.
        """
        ident = schema._require_str(
            run_id_or_session_id, "run_id_or_session_id", max_len=schema.MAX_ID_LEN, allow_empty=False
        )
        cost = schema.validate_usd(token_cost_usd, "token_cost_usd")
        norm_in = (
            schema._require_non_negative_int(input_tokens, "input_tokens")
            if input_tokens is not None
            else None
        )
        norm_out = (
            schema._require_non_negative_int(output_tokens, "output_tokens")
            if output_tokens is not None
            else None
        )
        norm_model = (
            schema._require_str(model, "model", max_len=schema.MAX_ID_LEN)
            if model is not None
            else None
        )

        updated_runs: list[str] = []
        updated_tombstones: list[str] = []
        matched_by: str | None = None
        now_iso = schema.utc_now_iso()

        def _split_float(total: float, count: int) -> list[float]:
            if count <= 1:
                return [total]
            base = round(total / count, 6)
            shares = [base] * (count - 1)
            shares.append(max(0.0, round(total - sum(shares), 6)))
            return shares

        def _split_int(total: int, count: int) -> list[int]:
            if count <= 1:
                return [total]
            base, rem = divmod(total, count)
            return [base + (1 if idx < rem else 0) for idx in range(count)]

        with self._lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                live_row = conn.execute(SELECT_BY_RUN_ID_SQL, (ident,)).fetchone()
                tomb_row = (
                    None
                    if live_row is not None
                    else conn.execute(SELECT_TOMBSTONE_BY_RUN_ID_SQL, (ident,)).fetchone()
                )
                targets: list[tuple[str, str, Any]] = []
                if live_row is not None:
                    matched_by = "run_id"
                    targets.append(("live", ident, live_row))
                elif tomb_row is not None:
                    matched_by = "run_id"
                    targets.append(("tombstone", ident, tomb_row))
                else:
                    sid_live = [
                        str(r["run_id"])
                        for r in conn.execute(SELECT_RUN_IDS_BY_SESSION_SQL, (ident,)).fetchall()
                    ]
                    sid_tombs = conn.execute(SELECT_TOMBSTONES_BY_SESSION_SQL, (ident,)).fetchall()
                    for rid in sid_live:
                        r = conn.execute(SELECT_BY_RUN_ID_SQL, (rid,)).fetchone()
                        if r is not None:
                            targets.append(("live", rid, r))
                    for t in sid_tombs:
                        targets.append(("tombstone", str(t["run_id"]), t))
                    if targets:
                        matched_by = "session_id"

                if not targets:
                    conn.execute("COMMIT")
                    return {
                        "matched": 0,
                        "updated": 0,
                        "matched_by": None,
                        "updated_runs": [],
                        "updated_tombstones": [],
                    }

                n = len(targets)
                cost_shares = _split_float(cost, n)
                in_shares = _split_int(norm_in, n) if norm_in is not None else [None] * n
                out_shares = _split_int(norm_out, n) if norm_out is not None else [None] * n

                for idx, (kind, rid, row_obj) in enumerate(targets):
                    share_cost = cost_shares[idx]
                    share_in = in_shares[idx]
                    share_out = out_shares[idx]
                    if kind == "live":
                        existing_canonical = str(row_obj["record_json"])
                        existing_obj = json.loads(existing_canonical)
                        updated_obj = json.loads(existing_canonical)
                        updated_obj["token_usage"]["cost_usd"] = share_cost
                        if share_in is not None:
                            updated_obj["token_usage"]["input_tokens"] = share_in
                        if share_out is not None:
                            updated_obj["token_usage"]["output_tokens"] = share_out
                        if norm_model is not None:
                            updated_obj["token_usage"]["model"] = norm_model
                        normalized = schema.validate_and_normalize_outcome(updated_obj)
                        encoded = schema.canonical_json(normalized)
                        if encoded == existing_canonical:
                            continue
                        _write_live_run(conn, normalized, encoded, now_iso)
                        _apply_rollup_update(conn, existing_obj, normalized)
                        updated_runs.append(rid)
                    else:
                        old_key, old_metrics = _tombstone_rollup_parts(row_obj)
                        new_in = share_in if share_in is not None else int(old_metrics[7])
                        new_out = share_out if share_out is not None else int(old_metrics[8])
                        new_metrics = (
                            old_metrics[0],
                            old_metrics[1],
                            old_metrics[2],
                            old_metrics[3],
                            old_metrics[4],
                            old_metrics[5],
                            old_metrics[6],
                            new_in,
                            new_out,
                            share_cost,
                            1 if share_cost > 0.0 else 0,
                        )
                        if new_metrics == old_metrics:
                            continue
                        _apply_rollup_key_delta(conn, old_key, old_metrics, old_key, new_metrics)
                        _upsert_tombstone_from_parts(
                            conn,
                            rid,
                            old_key,
                            new_metrics,
                            str(row_obj["pr_repo"] or ""),
                            row_obj["pr_number"],
                            str(row_obj["session_id"] or ""),
                            str(row_obj["pruned_at"]),
                        )
                        updated_tombstones.append(rid)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return {
            "matched": len(targets),
            "updated": len(updated_runs) + len(updated_tombstones),
            "matched_by": matched_by,
            "updated_runs": updated_runs,
            "updated_tombstones": updated_tombstones,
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


def _enforce_record_policy(
    run_id: str,
    normalized: dict[str, Any],
    *,
    allow_verified: bool,
    untrusted: bool,
    existing_status: str | None,
    existing_verified: float,
    existing_receipts: list[dict[str, Any]] | None,
    existing_session_id: str,
) -> None:
    new_status = str(normalized["status"])
    new_verified = float(normalized["impact"]["verified_monthly_usd"])
    if existing_status == schema.STATUS_REVERTED and new_status == schema.STATUS_VERIFIED:
        raise schema.ValidationError(f"cannot transition reverted run {run_id!r} back to verified")
    if not allow_verified and (new_status == schema.STATUS_VERIFIED or new_verified > 0.0):
        raise schema.ValidationError(
            "caller is not permitted to record status='verified' or verified_monthly_usd > 0"
        )
    if untrusted and existing_status is not None:
        if existing_status != new_status:
            raise schema.ValidationError(
                f"untrusted caller cannot change status of existing run {run_id!r}"
            )
        if existing_receipts is not None and existing_receipts != normalized["command_receipts"]:
            raise schema.ValidationError(
                f"untrusted caller cannot modify command_receipts of existing run {run_id!r}"
            )
        if existing_status == schema.STATUS_VERIFIED or existing_verified > 0.0:
            raise schema.ValidationError(
                f"untrusted caller cannot overwrite verified run {run_id!r}"
            )
        new_session_id = str(normalized.get("session_id") or "")
        if existing_session_id and new_session_id and existing_session_id != new_session_id:
            raise schema.ValidationError(
                f"untrusted caller cannot overwrite run {run_id!r} owned by another session"
            )


def _write_live_run(
    conn: sqlite3.Connection,
    normalized: dict[str, Any],
    encoded: str,
    now_iso: str,
) -> None:
    run_id = str(normalized["run_id"])
    usage = normalized["token_usage"]
    pr = normalized["pr"]
    impact = normalized["impact"]
    conn.execute(
        UPSERT_RUN_SQL,
        (
            run_id,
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
    _sync_run_refs(conn, normalized)


def _backfill_run_refs(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT run_id, trigger_kind, pr_state, record_json FROM outcome_runs WHERE record_json != '{}'"
    )
    for row in rows:
        try:
            obj = json.loads(str(row["record_json"]))
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        run_id = str(row["run_id"])
        pr = obj.get("pr") if isinstance(obj.get("pr"), dict) else {}
        repo = str(pr.get("repo") or "").strip()
        number = pr.get("number")
        if (
            repo
            and isinstance(number, int)
            and not isinstance(number, bool)
            and str(row["pr_state"]) != schema.PR_STATE_NONE
            and not schema.is_pr_review(str(row["trigger_kind"]), run_id)
        ):
            conn.execute(UPSERT_RUN_PR_SQL, (run_id, repo, number))
            conn.execute(proposals.DELETE_REFS_SQL, (run_id,))
            proposals.index_refs(conn, run_id, obj)
        session_id = str(obj.get("session_id") or "").strip()
        if session_id:
            conn.execute(UPSERT_RUN_SESSION_SQL, (run_id, session_id))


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


def migrate_legacy_ledger(
    base_path: str | Path,
    target_path: str | Path,
    store: OutcomeStore,
) -> dict[str, Any]:
    """Atomically migrate legacy ledger tables from ``base_path`` into ``store``.

    Copies ``outcome_runs``, ``run_findings``, ``outcome_daily_rollups``, and
    ``pruned_run_tombstones`` inside a single ``BEGIN IMMEDIATE`` transaction
    and records a ``migration_meta`` marker so partial prior runs are recovered
    instead of skipped and pruned historical rollups are never lost.
    """
    src_path = Path(base_path).resolve()
    dst_path = Path(target_path).resolve()
    if src_path == dst_path or not src_path.is_file():
        return {"migrated": False, "reason": "no_source", "runs": 0, "findings": 0, "rollups": 0}
    try:
        if src_path.stat().st_size == 0:
            return {"migrated": False, "reason": "empty_source", "runs": 0, "findings": 0, "rollups": 0}
    except OSError:
        return {"migrated": False, "reason": "no_source", "runs": 0, "findings": 0, "rollups": 0}

    with store._lock:
        dst = store._get_conn()
        marker = dst.execute(SELECT_META_SQL, (META_KEY_LEGACY_MIGRATED,)).fetchone()
        if marker is not None:
            return {
                "migrated": False,
                "reason": "already_migrated",
                "runs": 0,
                "findings": 0,
                "rollups": 0,
            }
        try:
            with closing(
                sqlite3.connect(f"{src_path.as_uri()}?mode=ro", uri=True, timeout=2.0)
            ) as src:
                src.row_factory = sqlite3.Row
                src_has_runs = _table_has_rows(src, "outcome_runs")
                src_has_rollups = _table_has_rows(src, "outcome_daily_rollups")
                if not src_has_runs and not src_has_rollups:
                    return {
                        "migrated": False,
                        "reason": "empty_legacy_tables",
                        "runs": 0,
                        "findings": 0,
                        "rollups": 0,
                    }

                def _read_table(table: str) -> tuple[list[str], list[tuple[Any, ...]]]:
                    if not _table_exists(src, table) or not _table_exists(dst, table):
                        return [], []
                    src_cols = [str(r[1]) for r in src.execute(f"PRAGMA table_info({table})").fetchall()]
                    dst_cols = {str(r[1]) for r in dst.execute(f"PRAGMA table_info({table})").fetchall()}
                    common = [c for c in src_cols if c in dst_cols]
                    if not common:
                        return [], []
                    col_sql = ", ".join(common)
                    return common, [tuple(r) for r in src.execute(f"SELECT {col_sql} FROM {table}").fetchall()]

                run_cols, run_rows = _read_table("outcome_runs")
                finding_cols, finding_rows = _read_table("run_findings")
                rollup_cols, rollup_rows = _read_table("outcome_daily_rollups")
                tomb_cols, tomb_rows = _read_table("pruned_run_tombstones")
                ref_cols, ref_rows = _read_table("outcome_proposal_refs")
                src_raw_buckets: dict[tuple[Any, ...], tuple[int | float, ...]] = {}
                if src_has_runs:
                    for b in src.execute(
                        """
                        SELECT
                            substr(timestamp, 1, 10), capability, capability_kind, trigger_kind,
                            status, pr_state, pr_edited_by_human,
                            CASE WHEN trigger_kind = 'pr' AND substr(run_id, 1, 17) != 'legacy-postmerge-' THEN 1 ELSE 0 END,
                            COUNT(*), SUM(findings_count), SUM(findings_fixed),
                            SUM(CASE WHEN trigger_kind = 'event' OR capability_kind = 'responder' OR time_to_triage_s IS NOT NULL THEN 1 ELSE 0 END),
                            SUM(incidents_avoided), SUM(modeled_monthly_usd), SUM(verified_monthly_usd),
                            SUM(input_tokens), SUM(output_tokens), SUM(token_cost_usd),
                            SUM(CASE WHEN token_cost_usd > 0 THEN 1 ELSE 0 END)
                        FROM outcome_runs
                        GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
                        """
                    ).fetchall():
                        vals = tuple(b)
                        src_raw_buckets[vals[:8]] = vals[8:]
        except (OSError, sqlite3.Error):
            return {"migrated": False, "reason": "source_unreadable", "runs": 0, "findings": 0, "rollups": 0}

        dst.execute("BEGIN IMMEDIATE")
        try:
            marker_again = dst.execute(SELECT_META_SQL, (META_KEY_LEGACY_MIGRATED,)).fetchone()
            if marker_again is not None:
                dst.execute("COMMIT")
                return {
                    "migrated": False,
                    "reason": "already_migrated",
                    "runs": 0,
                    "findings": 0,
                    "rollups": 0,
                }
            dst_was_empty = not (
                _table_has_rows(dst, "outcome_runs")
                or _table_has_rows(dst, "outcome_daily_rollups")
            )
            runs_copied = 0
            findings_copied = 0
            rollups_copied = 0

            if run_cols and run_rows:
                col_sql = ", ".join(run_cols)
                placeholders = ", ".join("?" for _ in run_cols)
                insert_sql = f"INSERT OR IGNORE INTO outcome_runs ({col_sql}) VALUES ({placeholders})"
                rec_idx = run_cols.index("record_json") if "record_json" in run_cols else -1
                for row_vals in run_rows:
                    cur = dst.execute(insert_sql, row_vals)
                    if cur.rowcount and cur.rowcount > 0:
                        runs_copied += 1
                        if not dst_was_empty and rec_idx >= 0 and row_vals[rec_idx]:
                            try:
                                rec_obj = json.loads(str(row_vals[rec_idx]))
                                if isinstance(rec_obj, dict) and rec_obj.get("schema") == schema.OUTCOME_SCHEMA:
                                    _apply_rollup_update(dst, None, rec_obj)
                            except (ValueError, TypeError):
                                pass

            if finding_cols and finding_rows:
                col_sql = ", ".join(finding_cols)
                placeholders = ", ".join("?" for _ in finding_cols)
                cur = dst.executemany(
                    f"INSERT OR IGNORE INTO run_findings ({col_sql}) VALUES ({placeholders})",
                    finding_rows,
                )
                findings_copied = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

            if tomb_cols and tomb_rows:
                col_sql = ", ".join(tomb_cols)
                placeholders = ", ".join("?" for _ in tomb_cols)
                dst.executemany(
                    f"INSERT OR IGNORE INTO pruned_run_tombstones ({col_sql}) VALUES ({placeholders})",
                    tomb_rows,
                )

            # No record_json remains to reconstruct pruned companion identities.
            if ref_cols and ref_rows:
                col_sql = ", ".join(ref_cols)
                placeholders = ", ".join("?" for _ in ref_cols)
                dst.executemany(
                    f"INSERT OR IGNORE INTO outcome_proposal_refs ({col_sql}) VALUES ({placeholders})",
                    ref_rows,
                )

            if dst_was_empty:
                if rollup_cols and rollup_rows:
                    col_sql = ", ".join(rollup_cols)
                    placeholders = ", ".join("?" for _ in rollup_cols)
                    cur = dst.executemany(
                        f"INSERT OR IGNORE INTO outcome_daily_rollups ({col_sql}) VALUES ({placeholders})",
                        rollup_rows,
                    )
                    rollups_copied = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                elif runs_copied > 0:
                    dst.execute(BACKFILL_ROLLUPS_SQL)
                    rollups_copied = int(
                        dst.execute("SELECT COUNT(*) FROM outcome_daily_rollups").fetchone()[0]
                    )
            elif rollup_cols and rollup_rows:
                col_sql = ", ".join(rollup_cols)
                placeholders = ", ".join("?" for _ in rollup_cols)
                for row_vals in rollup_rows:
                    cur = dst.execute(
                        f"INSERT OR IGNORE INTO outcome_daily_rollups ({col_sql}) VALUES ({placeholders})",
                        row_vals,
                    )
                    if cur.rowcount and cur.rowcount > 0:
                        rollups_copied += 1
                    elif len(row_vals) == 19:
                        key = row_vals[:8]
                        src_tot = row_vals[8:]
                        raw_tot = src_raw_buckets.get(key) or (0,) * 11
                        if int(src_tot[0]) > int(raw_tot[0]):
                            pruned_excess = tuple(s - r for s, r in zip(src_tot, raw_tot))
                            _apply_rollup_key_delta(dst, None, None, key, pruned_excess)
                            rollups_copied += 1

            if runs_copied > 0:
                _backfill_run_refs(dst)

            now_iso = schema.utc_now_iso()
            dst.execute(
                UPSERT_META_SQL,
                (
                    META_KEY_LEGACY_MIGRATED,
                    json.dumps(
                        {
                            "source": str(src_path),
                            "runs": runs_copied,
                            "findings": findings_copied,
                            "rollups": rollups_copied,
                        },
                        separators=(",", ":"),
                        allow_nan=False,
                    ),
                    now_iso,
                ),
            )
            dst.execute("COMMIT")
        except Exception:
            if dst.in_transaction:
                dst.execute("ROLLBACK")
            raise

    return {
        "migrated": True,
        "reason": "ok",
        "runs": runs_copied,
        "findings": findings_copied,
        "rollups": rollups_copied,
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
