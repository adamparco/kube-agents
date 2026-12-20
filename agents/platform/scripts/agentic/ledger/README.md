# Outcome, Evidence, and Value Ledger (`agentic.ledger`)

Primitive P5 stores structured `kube-agents.outcome/v1` run outcomes in SQLite
(WAL mode) with explicit covering indexes, an optional append-only JSONL mirror,
CAB/audit-ready evidence packets, read-only refinement proposals, and a
bounded-concurrency HTTP server.

## Core Principles

- **Modeled vs verified savings are strictly separated**: `modeled_monthly_usd`
  and `verified_monthly_usd` are never merged into a single column or field.
  Payloads containing merged impact keys (such as `total_monthly_usd`) are
  rejected during validation.
- **Reverted runs never count as verified savings**: When a run moves from
  `proposed` -> `verified` -> `reverted`, its row is updated idempotently in
  place (no duplicate rows) and excluded from `verified_monthly_usd` totals.
- **Window-aligned ROI**: `verified_roi_ratio` is computed as:
  `(verified_monthly_usd * (days / 30.0)) / (llm_cost_usd + host_monthly_usd * (days / 30.0))`.
  It returns `null` whenever `total_agent_cost_usd == 0` or
  `verified_monthly_usd == 0`. Modeled savings are excluded from ROI.
- **Indexed queries only**: Covering indexes on `timestamp`, `capability`,
  `status`, and `pr_state` plus an indexed `run_findings` table prevent full
  table scans on core queries.
- **Read-only refinements**: `refinements` never edits skills or criteria files
  in-pod. It emits structured proposals, PR markdown, and suggested unified
  diffs targeting `.kube-agents/criteria/<pack>.yaml`.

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
- `GET /api/value?days=30&host_monthly_usd=0` - Rolling-window JSON summary.
- `GET /api/value/export.csv` - Per-capability and totals CSV export.
- `GET /api/value/export.md` - QBR-ready Markdown summary.
- `GET /api/runs/<id>/evidence?format=json|md` - Evidence packet with `packet_sha256`.
- `GET /api/refinements?days=30&min_runs=5&max_close_rate=0.4&max_edit_rate=0.5` - Refinement proposals.
- `POST /api/runs` - Validate and idempotently upsert a `kube-agents.outcome/v1` record.

Set `LEDGER_AUTH_TOKEN` (or pass `--auth-token-env`) to require
`Authorization: Bearer <token>` on all `/api/*` routes.

## Web Console Integration

`a2a/cmd/web-console` exposes `GET /api/value` and a collapsible Value and ROI
summary card:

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

In deployed Platform Agent pods, no separate database, PVC, or sidecar is
required:

- The CLI `--db` flag defaults to `SESSION_KV_DB_PATH` (the existing SQLite WAL
  database `session_kv.db` on the `system-metadata` PVC).
- `session_kv_server.py` exposes `GET /v1/value`, `/v1/value/export.csv`,
  `/v1/value/export.md`, `/v1/value/refinements`,
  `/v1/value/runs/<id>/evidence`, and `POST /v1/value/runs` on loopback.
- `agent-api-auth` (`credential_proxy.py`) proxies the four read-only
  `GET /api/value*` routes behind `<agent>.<ns>.svc.cluster.local:8642` using
  `API_SERVER_KEY`; `POST /v1/value/runs` remains loopback-only.
- Set `VALUE_LEDGER_HOST_MONTHLY_USD` in `PlatformAgent` `spec.deployment.env`
  to include your monthly host runtime cost in `verified_roi_ratio`.
