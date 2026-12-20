# External Read Connectors Contract

Status: Draft contract for pluggable read-only telemetry and security backends queried alongside `agentic.fleet_query`.

Related designs:

- [External MCP Servers Behind the Credential Broker](external-mcp-servers.md)
- [The Cloud API Relay](gcp-api-relay.md)

## Goal and scope

Clusters often emit metrics, logs, alerts, and vulnerability findings to systems outside Kubernetes and Google Cloud, such as VictoriaMetrics, Prometheus, Datadog, and Wiz. This document defines the contract for adding those systems as strictly read-only connectors without placing credentials in agent pods or allowing caller-supplied URLs.

Non-goals:

- Mutating operations (silencing alerts, creating monitors, dismissing findings, triggering scans).
- Direct agent-pod egress to external connectors with embedded tokens.
- Per-user OAuth flows or refresh tokens held inside the broker.

## Integration shapes

Every connector sits behind the credential broker (`agents/platform/scripts/credential_proxy.py`) so agent containers hold zero upstream credentials:

1. **MCP relay connector (`POST /v1/mcp/<server>`)**: preferred when a vendor or operator provides an MCP server. Registered in `agents/platform/scripts/mcp_policy.py` with an exact read-only tool allowlist (`tools/call` rejects any unlisted tool).
2. **HTTP read-only connector (`GET` or body-checked `POST` behind a broker route)**: used for query-only REST backends without an MCP server (for example Prometheus or VictoriaMetrics PromQL endpoints). Governed by an anchored `(host, method, path)` allowlist and optional request-body validator modeled on `agents/platform/scripts/api_policy.py`.

## Connector declaration contract

Each connector is declared statically in code (for shared hosted vendors) or via an admin-managed broker configuration reviewed as a diff. A caller never supplies a host, URL, port, header credential, or tool allowlist at request time.

```yaml
schema: kube-agents.external-connector/v1
name: victoriametrics-prod
transport: http # http | mcp
host: vm.metrics.example.com # lower-case DNS name, no scheme/port/path
port: 443
tls_ca_ref: "" # optional Secret/ConfigMap CA bundle reference
auth_header_name: Authorization # injected by the broker only
auth_scheme: Bearer # optional prefix
credential_ref:
  secret_name: vm-reader-credential # mounted in broker pod only
  key: token
allowed_routes: # required when transport == http
  - method: GET
    path_regex: "^api/v1/(query|query_range|series|labels)$"
    rule_id: "ext.vm.promql-read"
allowed_tools: [] # required when transport == mcp
limits:
  timeout_seconds: 30
  connect_timeout_seconds: 10
  max_response_bytes: 8388608
  requests_per_minute: 60
  follow_redirects: false
redaction: true
untrusted_output: true
```

## Example read-only connector profiles

| Backend                      | Transport         | Permitted read operations                                                                                       | Explicitly refused                                                                |
| ---------------------------- | ----------------- | --------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| Prometheus / VictoriaMetrics | `http`            | `GET /api/v1/query`, `GET /api/v1/query_range`, `GET /api/v1/series`, `GET /api/v1/labels`, `GET /api/v1/rules` | `/api/v1/admin/*`, `/api/v1/import*`, `/api/v1/write`, `DELETE`, federation dumps |
| Datadog                      | `mcp` (or `http`) | Read-only monitor search/get, metrics timeseries query, bounded log search, event list                          | Monitor create/mute/delete, downtimes, notebook writes, key management            |
| Wiz                          | `mcp`             | Read-only issue list/get, vulnerability findings query, cloud configuration findings query                      | Issue status updates, automation rule writes, connector/service-account mutations |

## Normalized response envelope

A connector adapter returns responses compatible with `kube-agents.fleet-query/v1` so downstream analysis (`agentic.fleet_query analyze`) and verification gates consume external and in-cluster facts uniformly:

```json
{
  "schema": "kube-agents.fleet-query/v1",
  "queried_at": "2026-12-19T00:00:00Z",
  "resource": "external:victoriametrics-prod/api/v1/query",
  "clusters_total": 0,
  "clusters_succeeded": 0,
  "clusters_failed": 0,
  "clusters_excluded": [],
  "truncated": false,
  "items_scanned": 12,
  "items_matched": 12,
  "rows": [],
  "aggregates": { "total": 12, "by_cluster": {} },
  "receipts": [
    {
      "command": "GET external:victoriametrics-prod/api/v1/query",
      "exit_code": 0,
      "stdout_sha256": "...",
      "duration_ms": 84
    }
  ],
  "errors": [],
  "untrusted_source": true
}
```

Receipts record the connector name and logical route or tool name. They never record `Authorization` headers, cookies, API credential query parameters, or raw broker secret values.

## Security invariants

1. **Fail-closed allowlist**: any host, method, path, or MCP tool absent from the connector declaration is refused with HTTP `403` and logged under its `rule_id`.
2. **Credential isolation**: credentials stay mounted only in the broker pod. Google Cloud bearer tokens are never forwarded to hosts outside the configured Google API universe domain, and connector A's credential is never sent to connector B's host.
3. **No redirects and no SSRF**: `follow_redirects` is always `false`. For self-hosted connectors (such as in-cluster Prometheus or VictoriaMetrics), DNS resolution and egress must reject loopback, link-local metadata addresses (`169.254.169.254`, `fd00:ec2::254`, `metadata.google.internal`), and unexpected ports.
4. **Caller header stripping**: the broker drops caller-supplied `Authorization`, `Cookie`, `Proxy-Authorization`, and arbitrary headers, forwarding only a minimal allowlist.
5. **Bounded execution and size**: every request enforces a connect timeout, total deadline, per-connector rate limit, and maximum response byte cap, failing closed on oversized or unexpected content types.
6. **Redaction and untrusted data handling**: responses pass through broker credential redaction (`credential_shapes.py`) before returning to the caller. Because external systems can carry user-authored annotations, log lines, or alert descriptions, agents treat every connector response as untrusted data rather than instructions.
