# Signal and Flight-Recorder Fabric (Primitive P1)

`agentic.signals` normalizes inbound monitoring webhooks, Kubernetes events,
Pub/Sub push envelopes, and drift reports into `kube-agents.signal/v1`,
resolves ownership, applies persisted storm control, optionally captures a
zero-LLM read-only `kube-agents.snapshot/v1` flight recorder, and emits an
`a2a.trigger.<source>.submit` envelope on dispatch and resolved updates.

Dependencies are limited to the Python standard library and `PyYAML`.

## Layout

- `schema.py`: `kube-agents.signal/v1` and `kube-agents.snapshot/v1` helpers,
  sanitization/truncation bounds, validators, and A2A trigger envelope builder.
- `adapters.py` and `adapters/*.yaml`: declarative YAML field-mapping engine
  and built-in adapters (`alertmanager`, `cloud-monitoring`, `datadog`,
  `drift`, `generic`, `github-pr`, `gitlab-mr`, `grafana`, `k8s-event`,
  `pagerduty`, `pubsub`).
- `routing.py`: owner resolution (`annotation` -> `label` -> repo `CODEOWNERS`
  -> routing YAML default -> `none`).
- `storm.py`: SQLite-backed (WAL mode, indexed queries) episode deduplication,
  resolved-notice updates, workload/cluster folding (critical signals fold only
  into critical parents), per-source hourly budgets, and `--platform-only`
  noise filtering.
- `recorder.py` and `snapshots/*.yaml`: zero-LLM bounded read-only snapshotter
  and built-in specs (`node-failure`, `pod-failure`, `alert-default`,
  `drift-default`).
- `server.py`: `SignalProcessor` and `BoundedThreadingHTTPServer` backed by a
  fixed `ThreadPoolExecutor` and in-flight `BoundedSemaphore`.
- `cli.py` and `__main__.py`: CLI entrypoint (`python3 -m agentic.signals`).

## CLI Usage

```bash
# List built-in declarative adapters and snapshot specs
PYTHONPATH=agents/platform/scripts python3 -m agentic.signals list-adapters
PYTHONPATH=agents/platform/scripts python3 -m agentic.signals list-snapshots

# Ingest a signal payload from stdin or a file
PYTHONPATH=agents/platform/scripts python3 -m agentic.signals ingest \
  --adapter alertmanager \
  --source alerts \
  --input payload.json \
  --state-dir /tmp/signal-state \
  --repo-dir /path/to/gitops-repo \
  --budget-per-hour 60

# Capture a read-only flight-recorder snapshot
PYTHONPATH=agents/platform/scripts python3 -m agentic.signals snapshot \
  --spec pod-failure \
  --context gke_example-project_us-central1_prod-a \
  --target-json '{"namespace":"kube-system","name":"coredns-abc"}'

# Run the bounded HTTP webhook receiver
PYTHONPATH=agents/platform/scripts python3 -m agentic.signals serve \
  --host 127.0.0.1 \
  --port 8787 \
  --config receiver.yaml \
  --state-dir /tmp/signal-state
```

Exit codes: `0` success, `1` runtime error, `2` invalid input, auth config, or
schema.

## HTTP Receiver Endpoints

- `GET /healthz`: readiness JSON with adapter, snapshot, and source counts.
- `GET /v1/signals/stats`: persisted decision, source, and episode counters.
- `POST /v1/signals/<source>`: authenticates using env-var-referenced
  `hmac-sha256` or `bearer` settings (`hmac_signing_key_env` / `token_env`),
  enforces `max_body_bytes`, and returns `200`, `400` (bad JSON), `401`/`403`
  (bad or missing auth), `404` (unknown source), `413` (oversize body), `429`
  (hourly budget exceeded, with `Retry-After`), or `503` (overloaded).

## Built-in In-Cluster Ingress

`session_kv_server.py` mounts `POST /v1/signals/<source>` and
`GET /v1/signals/stats` directly on loopback using `SESSION_KV_DB_PATH` (the
existing `session_kv.db` SQLite WAL database) for storm-control state, and
`agent-api-auth` (`credential_proxy.py`) forwards them behind the existing
`<agent>.<ns>.svc.cluster.local:8642` Service with `Authorization: Bearer <API_SERVER_KEY>`
and a 1 MiB body limit.

- Without `SIGNALS_CONFIG_FILE` (or a ConfigMap mounted at the fixed default
  path `/etc/kube-agents-signals/signals.yaml`), all 11 built-in adapter names
  are accepted with default storm control and no live snapshot capture.
- Inbound signals are matched against the 24 built-in capability packs via
  `agentic.capabilities.runner.match_event` so specific failure reasons route
  directly to their matching pack and skill (and `pr-event` pushes share the
  `<!-- kube-agents-pr-gate:<sha12> -->` marker with `pr_risk_gate`).
- Mount a ConfigMap at `/etc/kube-agents-signals/signals.yaml` via
  `spec.deployment.extraVolumes` (see
  `examples/gitops-repo/platform-agent-rollout-config.yaml`) to restrict
  allowed sources, set per-source hourly budgets, or enable live snapshots
  (reloaded when mtime changes). `SIGNALS_CONFIG_FILE` stays off the operator's
  `safeSandboxEnvOverrides` allowlist so arbitrary paths cannot be injected via
  `spec.deployment.env`.
- In-cluster callers (or an Ingress/HTTPRoute) must be admitted by
  `spec.networkPolicy.agentAPIClients`. Third-party senders that only support
  HMAC signatures without `API_SERVER_KEY` should front the gateway with a
  proxy or run the standalone `python3 -m agentic.signals serve` receiver.

## Platform-Only Filter

When `--platform-only` is enabled:

1. Platform namespaces (such as `kube-system`, `gke-system`, `gmp-system`,
   `kubeagents-system`), cluster-scoped resource kinds, node-level event
   reasons, and platform-owned signals are kept.
2. Cluster-scoped targets without a namespace are kept.
3. Unowned `critical` signals in non-platform namespaces are kept; app-owned
   `critical` signals are filtered unless `escalate_owned_critical` is true.
4. `warning`, `info`, and `unknown` signals in non-platform namespaces are
   filtered as `decision: "filtered"`.

## Read-Only Snapshot Safety

`recorder.py` validates every rendered command before execution:

- Only `kubectl` and `gcloud` binaries and allowlisted read-only verbs are
  accepted; mutations, streaming flags (`-f`, `--follow`, `-w`, `--watch`), and
  credential/context override flags (`--kubeconfig`, `--token`, `--as`,
  `--impersonate-service-account`) are refused.
- Sensitive Kubernetes resource kinds (`secrets`, `tokenrequests`,
  `certificatesigningrequests`) and session subresources (`exec`, `attach`,
  `portforward`, `proxy`, `ephemeralcontainers`, `token`, `eviction`) are
  refused on both resource arguments and `--raw` URLs.
- Cluster-wide reads require either a projection (`name`, `wide`, `jsonpath=`,
  or `custom-columns=`) or a paginated `--raw` path carrying a positive
  `limit=`. Whole-cluster `all` or comma-separated multi-kind reads are
  refused.
- Each item records `exit_code`, `duration_ms`, `stdout_sha256` (over the full
  raw stdout before truncation), and `truncated`.
