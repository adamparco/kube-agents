"""Read confirmed proposal openings without manufacturing capability outcomes.

Session KV stores the proposal hook's verified openings independently of model
runs. Only the approved post-merge watcher reads the forge. Its observations
are separate from fix records, so a proposal alone never schedules a health
check, earns a clean merge or contributes savings.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import repo_ref

from . import proposals, schema
from .store import resolve_ledger_db_path

KNOWN_ORIGINS = frozenset(("chat", "console", "api", "event", "drift", "audit", "scheduled", "issue"))
OTHER = "other"
UNKNOWN = "unknown"
STATES = (schema.PR_STATE_OPEN, schema.PR_STATE_CLOSED, schema.PR_STATE_MERGED, UNKNOWN)
READ_TIMEOUT = 1.0
MAX_RECENT = 20
MAX_CANDIDATES = 64
LOOKBACK = timedelta(days=schema.MAX_RAW_WINDOW_DAYS)
REFRESH = timedelta(hours=1)
RETRY = timedelta(minutes=15)
CHECKS_TABLE = "value_proposal_checks"
OPENINGS_TABLE = "proposals_opened"
FIXES_TABLE = "post_merge_records"
TABLES_SQL = "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?, ?, ?)"
CREATE_CHECKS_SQL = """
CREATE TABLE IF NOT EXISTS value_proposal_checks (
    url TEXT PRIMARY KEY, state TEXT NOT NULL, checked_at TEXT NOT NULL, next_check TEXT
) WITHOUT ROWID
"""
UPSERT_CHECK_SQL = """
INSERT INTO value_proposal_checks (url, state, checked_at, next_check) VALUES (?, ?, ?, ?)
ON CONFLICT(url) DO UPDATE SET
    state=excluded.state, checked_at=excluded.checked_at, next_check=excluded.next_check
"""
CANDIDATES_SQL = """
SELECT p.url, p.origin, p.opened_at FROM proposals_opened p
LEFT JOIN post_merge_records m ON m.url = p.url
LEFT JOIN value_proposal_checks c ON c.url = p.url
WHERE p.opened_at BETWEEN ? AND ? AND m.url IS NULL
  AND (c.url IS NULL OR c.next_check <= ?)
ORDER BY c.checked_at, p.opened_at DESC, p.url LIMIT ?
"""


def _tables(conn: sqlite3.Connection) -> set[str]:
    names = (OPENINGS_TABLE, CHECKS_TABLE, FIXES_TABLE)
    return {row[0] for row in conn.execute(TABLES_SQL, names)}


def _identity(url: str) -> tuple[str, int] | None:
    match = proposals.GITHUB_PR.fullmatch(url) if isinstance(url, str) else None
    if not match or not repo_ref.is_github_slug(match[1]) or int(match[2]) > schema.MAX_SAFE_INT:
        return None
    return match[1].lower(), int(match[2])


def _bounds(start: datetime, end: datetime) -> tuple[str, str]:
    # Include offsets and subsecond precision, then apply the exact UTC bounds.
    pad = timedelta(days=1)
    return (start - pad).date().isoformat(), (end + pad + pad).date().isoformat()


def _in_window(raw: str, start: datetime, end: datetime) -> bool:
    try:
        return start <= schema.parse_timestamp(raw) <= end
    except (schema.ValidationError, OverflowError):
        return False


def summary(db_path: str | Path, window: dict[str, Any]) -> dict[str, Any] | None:
    """An independent count. No inference from a run, branch name or absent PR."""
    path = Path(db_path).resolve()
    if not path.is_file():
        return None
    start, end = (schema.parse_timestamp(window[k]) for k in ("start", "end"))
    origins: dict[str, int] = {}
    states = dict.fromkeys(STATES, 0)
    recent = []
    seen = set()
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=READ_TIMEOUT)) as conn:
            tables = _tables(conn)
            if OPENINGS_TABLE not in tables:
                return None
            # An unchecked opening isn't proof a PR is still open. A failed
            # post-merge read also stamps merge_checked_at, so never infer from it.
            checks = CHECKS_TABLE in tables
            fixes = FIXES_TABLE in tables
            sql = (
                "SELECT p.url, p.origin, p.opened_at, "
                + ("c.state, " if checks else "NULL, ")
                + ("m.closed_at, m.merged_at " if fixes else "NULL, NULL ")
                + "FROM proposals_opened p "
                + ("LEFT JOIN value_proposal_checks c ON c.url=p.url " if checks else "")
                + ("LEFT JOIN post_merge_records m ON m.url=p.url " if fixes else "")
                + "WHERE p.opened_at BETWEEN ? AND ? ORDER BY p.opened_at DESC, p.url"
            )
            for url, origin, opened, state, closed, merged in conn.execute(sql, _bounds(start, end)):
                identity = _identity(url)
                if not identity or identity in seen or origin not in KNOWN_ORIGINS or not _in_window(opened, start, end):
                    continue
                seen.add(identity)
                if merged:
                    state = schema.PR_STATE_MERGED
                elif closed:
                    state = schema.PR_STATE_CLOSED
                if state not in states:
                    state = UNKNOWN
                states[state] += 1
                origins[origin] = origins.get(origin, 0) + 1
                if len(recent) < MAX_RECENT:
                    recent.append({"number": identity[1], "origin": origin, "state": state, "opened_at": opened})
    except (sqlite3.Error, OSError):
        return None
    return {"opened": len(seen), "by_origin": origins, "by_state": states, "recent": recent}


def _primary_bindings(conn: sqlite3.Connection, requested: set[tuple[str, int]]) -> set[tuple[str, int]]:
    """One read-only ledger connection, only bounded indexed identity lookups."""
    if not requested:
        return set()
    filename = conn.execute("PRAGMA database_list").fetchone()[2]
    if not filename:
        return set()
    ledger = resolve_ledger_db_path(filename)
    try:
        with closing(sqlite3.connect(f"{ledger.as_uri()}?mode=ro", uri=True, timeout=READ_TIMEOUT)) as db:
            return {
                identity for identity in requested
                if db.execute(proposals.SELECT_PRIMARY_SQL, (proposals.GITHUB_FORGE, *identity)).fetchone()
            }
    except sqlite3.Error:
        return set()


def waiting(conn: sqlite3.Connection, now: datetime) -> list[tuple[str, str, int]]:
    """Only hook-confirmed GitHub openings not already in the fix queue."""
    if OPENINGS_TABLE not in _tables(conn):
        return []
    conn.execute(CREATE_CHECKS_SQL)
    end = now.astimezone(timezone.utc)
    start = end - LOOKBACK
    params = (*_bounds(start, end), end.isoformat(), MAX_CANDIDATES)
    candidates = []
    for url, origin, opened in conn.execute(CANDIDATES_SQL, params):
        identity = _identity(url)
        if identity and _in_window(opened, start, end):
            candidates.append((url, origin, identity))
    # An unknown origin needs a separate primary outcome binding as well as
    # the confirmed opener and the scoped provider's ownership check.
    primaries = _primary_bindings(conn, {key for _, origin, key in candidates if origin == OTHER})
    return [
        (url, *key) for url, origin, key in candidates
        if origin in KNOWN_ORIGINS or (origin == OTHER and key in primaries)
    ]


def record_check(conn: sqlite3.Connection, url: str, now: datetime, state: str, done: bool) -> None:
    """Rotate unsuccessful reads, and retry delivery without claiming a fix."""
    stamp = now.astimezone(timezone.utc)
    delay = RETRY if state == UNKNOWN else REFRESH
    next_check = None if done else (stamp + delay).isoformat()
    with conn:
        conn.execute(UPSERT_CHECK_SQL, (url, state, stamp.isoformat(), next_check))
