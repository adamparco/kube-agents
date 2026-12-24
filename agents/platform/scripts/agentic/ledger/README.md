# Outcome, Evidence, and Value Ledger (`agentic.ledger`)

Primitive P5 stores structured `kube-agents.outcome/v1` run outcomes in SQLite
(`WAL` by default; configurable via `SQLITE_JOURNAL_MODE`, e.g. `DELETE` under
gVisor) with explicit covering indexes, compact tombstones for pruned runs, an
optional append-only JSONL mirror, CAB/audit-ready evidence packets, read-only
refinement proposals, and a bounded-concurrency HTTP server.

## Core Principles

- **Modeled vs verified savings are strictly separated**: `modeled_monthly_usd`
  and `verified_monthly_usd` are never merged into a single column or field.
  Payloads containing merged impact keys (such as `total_monthly_usd`) are
  rejected during validation.
- **Strict verified savings**: Only runs with `status=verified` and an
  unclosed, non-open pull request (`pr.state` of `merged` or `none`) count
  toward `verified_monthly_usd`. When a PR is closed or a run moves to
  `reverted`, its row and daily rollup are updated idempotently in place (no
  duplicate rows, including after pruning via `pruned_run_tombstones`) and
  excluded from verified totals.
- **Window-aligned ROI**: `verified_roi_ratio` is computed as:
  `(verified_monthly_usd * (days / 30.0)) / (llm_cost_usd + host_monthly_usd * (days / 30.0))`.
  It returns `null` whenever `total_agent_cost_usd == 0` or
  `verified_monthly_usd == 0`. Modeled savings are excluded from ROI.
  Pack filters retain the pack's share of host cost based on the unfiltered
  run count, including historical daily rollups.
- **Outcomes vs reviews**: `findings_total` counts observations, not unique
  issues. Summary `findings_fixed` counts only verified non-review outcomes
  under the same state rule as savings. PR-gate clearances are separate in
  `findings_cleared_on_review`. Packets retain the original reported count and
  add its classification. Triage counts are runs, not unique incidents.
- **Tracked proposals**: `prs_opened` counts distinct forge/repo/number
  identities in the reporting window, not the number of runs referencing a PR
  or proof of its creation date. A GitHub proposal with the primary PR and
  other canonical same-repository PR URLs in `evidence_refs` also tracks those
  companions. Companion-only states are unknown, never copied from the primary.
  Rates are unavailable if PR states or identities are missing. Pre-upgrade
  tombstones retain only primary repo and number, not companion links or forge.
- **Confirmed GitHub openings**: The unfiltered in-cluster report also
  shows `proposal_activity` from the installation's confirmed proposal hooks.
  These known-origin openings overlap tracked proposals. Do not sum them.
  An opening does not imply an outcome, a merge, or a deployed fix. Unknown
  means no reliable state was observed, not that the PR is still open.
- **Lifecycle observation**: A scheduled `post-merge-check` can be present
  and return success while the feature is off. To observe lifecycle state
  without posting reports, configure `KUBEAGENTS_POST_MERGE_CHECK=silent`
  in the [deployment environment](../../../../../docs/site/src/content/docs/deploy/autonomy-pilot.md).
  This does not turn on auto-merge. The watcher shares its read budget between
  the fix queue and confirmed GitHub proposals outside that queue. Scoped
  repository and author checks still apply. A missing read permission, a
  missing source branch identity or an absent record can leave a state
  unknown. Check the PR itself before acting. A status update alone cannot
  establish measured savings.
- **Receipt coverage**: Counts apply to `receipt_runs_sampled` (at most 10 per
  capability). Only full stdout SHA-256 values count. Packet and report hashes
  attest to recorded content, not to command output that wasn't captured.
- **Indexed queries only**: Covering indexes on `timestamp`, `capability`,
  `status`, and `pr_state` plus an indexed `run_findings` table prevent full
  table scans on core queries.
- **Read-only refinements**: `refinements` never edits skills or criteria files
  in-pod. It emits structured proposals, PR markdown, and suggested unified
  diffs targeting `.kube-agents/criteria/<pack>.yaml`.

## Fleet Query receipts

Pass a list of intact `receipt_bundle` objects from this run as `receipt_bundles`
in the outcome sent to `record_outcome` or `agentic.ledger record`. Keep
`command_receipts` for other reads. For example, to join a saved K8s summary
with an outcome locally without retyping any hashes:

```bash
jq --slurpfile query summary.json '.receipt_bundles = [$query[].receipt_bundle]' outcome.json |
  PYTHONPATH=agents/platform/scripts python3 -m agentic.ledger record --db ledger.db --input -
```

Each bundle samples up to eight reads. A run accepts up to 32 bundles. Fleet
Query records the UTC completion time and hashes complete stdout or the allowed
HTTP response body per page, before filtering rows. GCP multi-project queries
return a bundle per project. The handoff uses fixed operation labels, never
arguments, URLs, excerpts or raw output. Failed, partial or refused reads have
no output digest. Cached reads, local input files, overflow and invalid bundles
leave gap counts in `evidence_refs`. Receipt coverage counts recorded rows only.

The checksum catches copy errors, not fabricated or replayed evidence. Bundles
are untrusted input. They neither verify execution nor promote an outcome.
For commands without a collector, leave missing fields empty. Never substitute
a command, summary, file, excerpt or packet hash for a stdout digest.

## CLI Usage

Run with `PYTHONPATH=agents/platform/scripts python3 -m agentic.ledger <cmd>`:

```bash
# Record or update a run (JSON file or '-' for stdin)
PYTHONPATH=agents/platform/scripts python3 -m agentic.ledger record \
  --db /tmp/ledger.db --input outcome.json --jsonl /tmp/ledger.jsonl

# Summarize rolling window metrics (json | md | csv | card)
PYTHONPATH=agents/platform/scripts python3 -m agentic.ledger summary \
  --db /tmp/ledger.db --days 30 --host-monthly-usd 120 --format md

# Generate a CAB/audit evidence packet with packet_sha256 digest (json | md)
PYTHONPATH=agents/platform/scripts python3 -m agentic.ledger evidence \
  --db /tmp/ledger.db --run-id run-001 --format json

# Detect capabilities needing criteria refinement (json | md)
PYTHONPATH=agents/platform/scripts python3 -m agentic.ledger refinements \
  --db /tmp/ledger.db --days 30 --min-runs 5 --max-close-rate 0.4 --max-edit-rate 0.5

# Import legacy audit_report_store and post_merge JSON/JSONL exports (read-only)
PYTHONPATH=agents/platform/scripts python3 -m agentic.ledger import-legacy \
  --db /tmp/ledger.db --source-dir /path/to/legacy

# Serve the bounded HTTP API
PYTHONPATH=agents/platform/scripts python3 -m agentic.ledger serve \
  --db /tmp/ledger.db --host 127.0.0.1 --port 8710 --host-monthly-usd 120
```

## HTTP Endpoints

- `GET /healthz` - Liveness probe (unauthenticated).
- `GET /api/value?days=30&pack=&host_monthly_usd=0` - Rolling-window JSON summary.
- `GET /api/value/export?format=csv|markdown&days=30&pack=` - Leadership CSV or
  Markdown export with `evidence_sha256`, receipt digests, and `report_sha256`.
- `GET /api/value/export.csv` - Per-capability and totals CSV export.
- `GET /api/value/export.md` - QBR-ready Markdown summary.
- `GET /api/value/runs/<id>/evidence?format=json|md` (alias
  `/api/runs/<id>/evidence`) - Evidence packet with `packet_sha256` and
  `run_content_sha256`.
- `GET /api/value/refinements?days=30&min_runs=5&max_close_rate=0.4&max_edit_rate=0.5`
  (alias `/api/refinements`) - Refinement proposals.
- `POST /api/runs` - Validate and idempotently upsert a `kube-agents.outcome/v1` record.

Set `LEDGER_AUTH_TOKEN` (or pass `--auth-token-env`) to require
`Authorization: Bearer <token>` on all `/api/*` routes. Non-loopback bind hosts
are refused unless a bearer token is configured.

## Web Console Integration

`a2a/cmd/web-console` exposes `GET /api/value?days=30&pack=`,
`GET /api/value/export?format=csv|markdown&days=30&pack=`, and
`GET /api/value/runs/{run_id}/evidence?format=json|md` alongside a collapsible
Value and ROI summary card with `7d / 30d / 90d` selection and one-click CSV and
Markdown downloads:

- `VALUE_LEDGER_URL`: Base URL of the ledger HTTP server (http/https only;
  redirects, userinfo, and link-local/metadata hosts are refused).
- `VALUE_LEDGER_FILE`: Local JSON summary file used when `VALUE_LEDGER_URL` is
  unset.
- `VALUE_LEDGER_AUTH_TOKEN`: Optional bearer token forwarded when querying
  `VALUE_LEDGER_URL`.

When neither `VALUE_LEDGER_URL` nor `VALUE_LEDGER_FILE` is set, `web-console`
automatically falls back to `HERMES_URL + "/api/value"` using `API_SERVER_KEY`.
Older gateways that return HTTP 404, 405, or 501 map to HTTP 200 with
`{"configured": false}` so the summary card stays hidden.

## Built-in In-Cluster Storage

In deployed Platform Agent pods, no separate external database server, PVC, or
sidecar is required:

- By default (`AGENTIC_ISOLATE_DBS=1`), the ledger stores data in sibling
  SQLite file `outcome_ledger.db` next to `session_kv.db` on the
  `system-metadata` PVC. Set `AGENTIC_SHARED_DB=1` (or `AGENTIC_ISOLATE_DBS=0`)
  to keep ledger tables inside `session_kv.db`.
- When `--db` is omitted, the CLI resolves `SESSION_KV_DB_PATH` through
  `resolve_ledger_db_path()` so CLI commands target the same `outcome_ledger.db`
  file as `runtime_bridge` and `GET /api/value`.
- `SQLITE_JOURNAL_MODE` defaults to `WAL`; set `SQLITE_JOURNAL_MODE=DELETE` on
  filesystems or sandboxes (such as gVisor) that disallow WAL shared memory.
- `session_kv_server.py` exposes `GET /v1/value`, `/v1/value/export.csv`,
  `/v1/value/export.md`, `/v1/value/refinements`,
  `/v1/value/runs/<id>/evidence`, and `POST /v1/value/runs` on loopback.
- `agent-api-auth` (`credential_proxy.py`) proxies the read-only `GET /api/value*`
  routes behind `<agent>.<ns>.svc.cluster.local:8642` using `API_SERVER_KEY`;
  `POST /v1/value/runs` remains loopback-only.
- Set `VALUE_LEDGER_HOST_MONTHLY_USD` in `PlatformAgent` `spec.deployment.env`
  to include your monthly host runtime cost in `verified_roi_ratio`.
