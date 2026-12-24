# Fleet Query & Sense Layer (`agentic.fleet_query`)

Read-only CLI and Python package for gathering, projecting, filtering, analyzing, and pricing live fleet state using `kube-agents.fleet-query/v1` and `kube-agents.analysis/v1`.

For pluggable external observability and security read backends (VictoriaMetrics, Prometheus, Datadog, Wiz), see [External Read Connectors](../../../../../docs/designs/external-read-connectors.md).

## CLI entrypoint

Run with `agents/platform/scripts` on `PYTHONPATH`:

```bash
PYTHONPATH=agents/platform/scripts python3 -m agentic.fleet_query <subcommand> [flags]
```

Exit codes:

- `0`: success (including partial multi-cluster scatter-gather failures where at least one cluster succeeded; inspect `errors[]`).
- `1`: runtime, upstream HTTP, timeout, analysis execution, or all-cluster failure.
- `2`: invalid arguments, query syntax, or malformed input.
- `3`: policy refusal (blocked Kubernetes resource, disallowed GCP host/path/method/body, missing auth mode, non-allowlisted knowledge URL, or disallowed analysis AST).

## Subcommands

### `k8s`

Bounded, paginated scatter-gather queries across clusters using `kubectl get --raw` with explicit `limit=` and `continue=` pagination. Reads of `secrets` (by resource name, shortname, raw path, or percent-encoded path) are refused with exit `3`.

```bash
PYTHONPATH=agents/platform/scripts python3 -m agentic.fleet_query k8s \
  --resource pods \
  --clusters example-proj/us-central1/prod-a,example-proj/us-east1/prod-b \
  --namespace kube-system \
  --fields 'name=metadata.name,phase=status.phase,app=metadata.labels["k8s-app"],images=spec.containers[*].image' \
  --where 'status.phase==Running' \
  --group-by phase \
  --page-size 100 \
  --max-workers 4
```

Key behaviors:

- Accepts `--clusters project/location/cluster,...` (mapped to `gke_<p>_<l>_<c>`) and `--contexts ctx1,ctx2`, or discovers contexts via `kubectl config get-contexts -o name` when omitted.
- Honors `--exclude` (by context name, `project/location/cluster`, or cluster name) and records excluded targets in `clusters_excluded`.
- Resolves common core and group resources directly and falls back to `kubectl api-resources --no-headers` when `--group`/`--version` are omitted.
- Supports dot-path projections with `[0]`, `[*]`, and bracketed or quoted keys containing dots or slashes.
- Supports repeatable AND-ed `--where` predicates: `==`, `!=`, `>`, `>=`, `<`, `<=`, `in`, `not_in`, `contains`, `exists`, `!exists`.
- Returns command receipts (`command`, `exit_code`, `timestamp`, `stdout_sha256`, `duration_ms`) and optional atomic TTL caching via `--cache-dir` and `--cache-ttl`.
- For the [outcome ledger](../ledger/README.md#fleet-query-receipts), use the bounded `receipt_bundle` in the result, including `--summary` and `--out`. The `receipt_summary.sha256` covers receipt metadata, not stdout.

### `gcp`

Read-only REST wrapper enforcing `api_policy.API_READ_ROUTES` (GET routes plus `POST logging.googleapis.com/v2/entries:list` with strict body validation).

```bash
PYTHONPATH=agents/platform/scripts python3 -m agentic.fleet_query gcp \
  --path container.googleapis.com/v1/projects/example-proj/locations/-/clusters \
  --project example-proj \
  --auth-mode adc
```

Auth modes:

- `auto` (default): uses `CREDENTIAL_PROXY_URL` (or `CREDENTIAL_PROXY_EXEC_URL`) via `credential_proxy_client.ApiSession` when set; refuses with exit `3` otherwise (never falls back to ADC silently).
- `broker`: requires the credential broker URL env var and projected caller token file.
- `adc`: invokes `gcloud auth application-default print-access-token` explicitly without printing or caching the token, sets `x-goog-user-project` when `--project` is provided, and disables HTTP redirects.

### `analyze`

Executes AST-validated read-only Python over JSON input (`data` preloaded) inside an isolated subprocess (`python3 -I -S`, `env={}`, read-only temp working directory, `RLIMIT_CPU`, `RLIMIT_AS`, `RLIMIT_FSIZE`, `RLIMIT_NOFILE`, wall-clock timeout, and output size cap).

```bash
PYTHONPATH=agents/platform/scripts python3 -m agentic.fleet_query analyze \
  --code 'result = {"p95_cpu": percentile([parse_k8s_qty(x) for x in data], 95)}' \
  --input cpus.json
```

Preloaded pure helpers: `math`, `statistics`, `datetime`, `collections`, `re`, `itertools`, `functools`, `json`, `decimal` (public non-module attributes only), `percentile(vals, p)`, and `parse_k8s_qty(value, kind="auto")` (returns CPU cores or memory GiB).

### `price`

Estimates hourly and monthly USD public list prices by reusing `cloud_billing_pricing.py` when importable, with optional SKU caching and a transparent fallback catalog.

```bash
PYTHONPATH=agents/platform/scripts python3 -m agentic.fleet_query price \
  --cpu-cores 4 --memory-gib 16 --region us-central1 --mode autopilot --tier spot
```

Also provides `pad_autopilot_ratio` (1:1 to 1:6.5 CPU-to-memory GiB bounds) and `calculate_extended_channel_surcharge` (`--release-channel extended`, USD 0.50 per cluster per hour in addition to the base management fee during the extended support window).

### `knowledge`

Cached read-only parser for authoritative metadata without hardcoded stale advisory tables:

- `bulletin`: GKE Security Bulletins from JSON, Atom/RSS XML, or HTML (`--input` or allowlisted HTTPS URL on `cloud.google.com` / `docs.cloud.google.com`).
- `openvex`: OpenVEX JSON statements with status counts (`--input` or allowlisted `--url`).
- `tf-schema`: `terraform`/`tofu providers schema -json` extraction of `force_new` and `requires_replace` attributes (`--input`).
- `crd-schema`: Kubernetes CRD OpenAPI v3 schema extraction (`--input` or single-object `kubectl get crd/<name> -o json` via `--crd` or `--query`).

## Module layout

- `cli.py`, `__main__.py`: argument parsing, JSON rendering, and exit-code mapping.
- `discovery.py`: cluster/context parsing, exclusion matching, and bounded kubeconfig/`gcloud` discovery.
- `k8s.py`: paginated multi-cluster query execution, projection, filtering, and aggregation.
- `gcp.py`: allowlisted GCP REST client supporting broker relay and explicit ADC modes.
- `analyzer.py`: AST validator, quantity/percentile helpers, and isolated subprocess runner.
- `pricing.py`: GKE compute pricing estimator, Autopilot ratio padding, and Extended-channel surcharge.
- `knowledge.py`: SSRF-safe allowlisted fetcher and parsers for bulletins, OpenVEX, Terraform schemas, and CRDs.
- `cache.py`: atomic SHA-256-keyed TTL file cache.
