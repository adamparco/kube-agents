"""Compact reporting references, independent of the primary PR lifecycle binding.

A linked proposal must not make a primary PR's merge verify a different PR.
Keep only identities after pruning, just as for the primary tombstone binding.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

import repo_ref

from . import schema

GITHUB_FORGE = "github"
PROPOSAL_STATUSES = frozenset((schema.STATUS_PROPOSED, schema.STATUS_VERIFIED, schema.STATUS_REVERTED))
DAY_END_SUFFIX = "T23:59:59Z"
GITHUB_PR = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9][0-9]{0,15})/?", re.ASCII)
CREATE_REFS_SQL = """
CREATE TABLE IF NOT EXISTS outcome_proposal_refs (
    run_id TEXT NOT NULL,
    forge TEXT NOT NULL,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    is_primary INTEGER NOT NULL,
    PRIMARY KEY (run_id, forge, repo, number)
) WITHOUT ROWID
"""
CREATE_IDENTITY_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_proposal_identity
ON outcome_proposal_refs (forge, repo, number, is_primary, run_id)
"""
SELECT_PRIMARY_SQL = """
SELECT run_id FROM outcome_proposal_refs
WHERE forge = ? AND repo = ? AND number = ? AND is_primary = 1
"""
DELETE_REFS_SQL = "DELETE FROM outcome_proposal_refs WHERE run_id = ?"
INSERT_REFS_SQL = "INSERT INTO outcome_proposal_refs VALUES (?, ?, ?, ?, ?)"

# Only project PR-bearing rows in the indexed time range. A companion link has
# no reported state. Prefer a structured observation even if a link is newer.
# A NULL bucket is the independently deduplicated whole-window count.
SUMMARY_SQL = """
WITH observations AS (
    SELECT r.capability, r.run_id, r.timestamp, r.pr_state, r.pr_edited_by_human,
           p.forge, p.repo, p.number, p.is_primary
    FROM outcome_runs r JOIN outcome_proposal_refs p ON p.run_id = r.run_id
    WHERE r.timestamp BETWEEN :start AND :end AND r.pr_state != 'none'
      AND (:cap IS NULL OR r.capability = :cap)
    UNION ALL
    SELECT t.capability, t.run_id, t.day, t.pr_state, t.pr_edited_by_human,
           COALESCE(p.forge, ''), COALESCE(p.repo, t.pr_repo),
           COALESCE(p.number, t.pr_number), COALESCE(p.is_primary, 1)
    FROM pruned_run_tombstones t LEFT JOIN outcome_proposal_refs p ON p.run_id = t.run_id
    WHERE :rollups AND t.day BETWEEN substr(:start, 1, 10) AND substr(:end, 1, 10)
      AND t.is_pr_review = 0 AND t.pr_state != 'none' AND t.pr_repo != '' AND t.pr_number > 0
      AND (:cap IS NULL OR t.capability = :cap)
), buckets AS (
    SELECT capability AS bucket, * FROM observations
    UNION ALL SELECT NULL AS bucket, * FROM observations
), ranked AS (
    SELECT *, ROW_NUMBER() OVER (
        PARTITION BY bucket, forge, repo, number
        ORDER BY is_primary DESC, (pr_state = 'merged') DESC, timestamp DESC, run_id DESC
    ) AS position
    FROM buckets
)
SELECT bucket, SUM(is_primary) AS primary_runs, SUM(position = 1) AS prs_opened,
       SUM(position = 1 AND NOT is_primary) AS prs_state_unknown,
       SUM(position = 1 AND is_primary AND pr_state = 'merged' AND NOT pr_edited_by_human) AS prs_merged_unedited,
       SUM(position = 1 AND is_primary AND pr_state = 'merged' AND pr_edited_by_human) AS prs_merged_edited,
       SUM(position = 1 AND is_primary AND pr_state = 'closed') AS prs_closed
FROM ranked GROUP BY bucket
"""


def index_refs(conn: sqlite3.Connection, run_id: str, record: dict[str, Any]) -> None:
    """Index one non-review proposal, including same-repo GitHub companions."""
    pr = record["pr"]
    forge = str(pr.get("forge") or "").lower()
    repo = str(pr["repo"]).strip()
    number = pr["number"]
    if not repo or not number or number < 1:
        return
    numbers = {number}
    if forge == GITHUB_FORGE:
        repo = (repo_ref.try_github_slug(repo) or repo).lower()
        # Only use canonical proposal links listed alongside the primary URL.
        # Never scrape free text, issue links, other repos or review comments.
        refs = record.get("evidence_refs")
        if record.get("status") in PROPOSAL_STATUSES and isinstance(refs, list):
            linked = {
                int(match[2]) for ref in refs
                if isinstance(ref, str) and (match := GITHUB_PR.fullmatch(ref))
                and match[1].lower() == repo and int(match[2]) <= schema.MAX_SAFE_INT
            }
            if number in linked:
                numbers.update(linked)
    conn.executemany(
        INSERT_REFS_SQL,
        ((run_id, forge, repo, n, int(n == number)) for n in sorted(numbers)),
    )


def github_primary_ids(conn: sqlite3.Connection, repo: str, number: int) -> set[str]:
    """Match a post-merge repository URL to GitHub runs, never to other forges.

    Webhook delivery may use a bare slug, which still uses the existing exact
    binding. An extra identity match requires a public GitHub host. A linked
    companion must never receive the primary's status, verification or cost.
    """
    slug = repo_ref.try_github_slug(repo, require_host=True)
    if not slug:
        return set()
    args = (GITHUB_FORGE, slug.lower(), number)
    return {row[0] for row in conn.execute(SELECT_PRIMARY_SQL, args)}


def summarize(
    conn: sqlite3.Connection, start: str, end: str, capability: str | None, rollups: bool,
) -> dict[str | None, dict[str, int]]:
    """Use the same timestamp/day boundaries as the metrics in this transaction."""
    if rollups:
        start, end = start[:10], end[:10] + DAY_END_SUFFIX
    params = {"start": start, "end": end, "cap": capability, "rollups": rollups}
    return {
        row["bucket"]: {key: row[key] for key in row.keys() if key != "bucket"}
        for row in conn.execute(SUMMARY_SQL, params)
    }
