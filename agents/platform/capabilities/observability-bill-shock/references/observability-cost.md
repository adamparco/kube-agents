# Observability Bill Shock Reference

Use this procedure with `economics-advisor` to diagnose and reduce Cloud Logging
and Google Cloud Managed Service for Prometheus (GMP) ingestion costs.

## 1. Cloud Logging Ingestion

### Detection

- Inspect existing sinks and exclusions first:
  - `agentic.fleet_query gcp --path logging.googleapis.com/v2/projects/<p>/sinks --project <p> --auth-mode auto`
    (inspect `_Default` specifically with `.../sinks/_Default` before proposing
    any sink update; use `--auth-mode adc` only outside the credential broker
    when explicitly authorized).
  - Check `_Default` for missing exclusion filters and check for duplicate
    custom sinks copying the same verbose logs.
- Query ingestion metrics via `monitoring.googleapis.com/v3/projects/<p>/timeSeries`:
  - `logging.googleapis.com/billing/bytes_ingested`
  - `logging.googleapis.com/byte_count` (grouped by `resource.type`,
    `resource.labels.namespace_name`, `resource.labels.container_name`, `severity`)
  - `logging.googleapis.com/log_entry_count`
- Sample noisy entries (bounded `pageSize`) via `POST logging.googleapis.com/v2/entries:list`
  to check whether `stderr` is being tagged as `ERROR`.

### Probe cadence and attribution

- At steady state, model each configured HTTP probe separately:
  `opportunities = replicas * window_seconds / period_seconds`. Sum matching
  probes, accounting for changing replica counts and paths. Readiness retries,
  startup gates, sampling and logging behavior can break a one-to-one mapping.
- Compare against **observed** entries for the same cluster, workload, path
  and UTC window. Even exact agreement is a consistency check, not caller
  attribution. Require request-level source evidence to assign counts or
  percentages. A different path or off-cadence entry does not identify a
  customer or scanner. Leave the residual unattributed without that evidence.
- Configuration, line counts and payload size are not billable ingestion.
  Check routing, exclusions, ingestion bytes and the project's remaining
  allowance before estimating charges. Do not infer a per-cluster bill from
  project totals or project a brief sample as a sustained trend.

### `stderr` Mapped to `ERROR`

- GKE's default Fluent Bit pipeline assigns `severity=ERROR` to unstructured
  lines written to `stderr`, even when the payload is `INFO`, `DEBUG`, or a
  library access/progress log.
- Flag this when `logName` ends in `stderr` and `severity=ERROR` while message
  bodies contain `INFO`, `DEBUG`, `WARNING`, or structured health-check noise.
- Recommend two complementary fixes:
  1. **Root fix (preferred):** Emit structured JSON logs with an explicit
     `severity` field, or route `INFO`/`DEBUG` logs to `stdout`.
  2. **Immediate containment:** Add a narrow exclusion filter (or `sample(insertId, 0.05)`)
     matching only the verified noisy workload and severity/pattern while
     preserving genuine `ERROR` entries.

### Pricing (Always Compute with `agentic.fleet_query analyze`)

- Public list-price benchmark (verify against `billing_export_queries.py` when
  enabled, or a user-supplied rate):
  - Cloud Logging ingestion: `$0.50/GiB` above the `50 GiB/project/month` free
    allotment (`1 TiB = 1024 GiB`).
  - State explicitly whether the `50 GiB` project allotment is already consumed
    by baseline logs (when evaluating an incremental spike alone, report gross
    `gib * 0.50` and note the `$25.00` free-tier offset when net of the 50 GiB
    allotment so the reader sees both exact numbers).
  - Storage retention: first 30 days included; `$0.01/GiB/month` beyond 30 days.
- Example `analyze` input and snippet:
  ```python
  # data = {"tib_per_month": 12, "rate_per_gib": 0.50, "free_gib": 50, "drop_fraction": 0.95}
  gib = data["tib_per_month"] * 1024
  gross = round(gib * data["rate_per_gib"], 2)
  net_after_free = round(max(0, gib - data["free_gib"]) * data["rate_per_gib"], 2)
  saved = round(gross * data["drop_fraction"], 2)
  result = {"gib": gib, "gross_monthly_usd": gross, "net_after_free_usd": net_after_free, "modeled_monthly_usd": saved}
  ```

### GitOps Exclusion Filter Manifest

Prefer additive Terraform (`google_logging_project_exclusion`), which creates an
independent exclusion without touching `_Default`'s filter or sibling
exclusions. Never exclude `cloudaudit.googleapis.com` (audit logs), security
logs, or unverified `ERROR` logs.

> **Important (Config Connector `LoggingLogSink` on `_Default`):** Reconciling a
> `LoggingLogSink` with `spec.resourceID: _Default` is **authoritative** over
> both `spec.filter` and `spec.exclusions[]`. Never omit `spec.filter` or emit
> only a single new exclusion without importing existing ones: doing so wipes
> all prior exclusions and clears `_Default`'s built-in filter (which excludes
> `cloudaudit.googleapis.com/activity`, `system_event`, and `access_transparency`
> logs already stored in `_Required`), causing silent double ingestion/billing
> or loss of cost controls. Always read the live `_Default` sink first via
> `agentic.fleet_query gcp --path logging.googleapis.com/v2/projects/<p>/sinks/_Default --project <p> --auth-mode auto`
> and copy its exact `filter` and every existing `exclusions[]` entry, then
> append the new exclusion (or use an additive `google_logging_project_exclusion`
> resource, or a targeted merge-preserving patch).

Config Connector example (`logging-exclusion.yaml`, only after importing the
live `_Default` `filter` and all existing `exclusions[]`):

```yaml
apiVersion: logging.cnrm.cloud.google.com/v1beta1
kind: LoggingLogSink
metadata:
  name: default-sink-exclusions
  namespace: logging-system
  annotations:
    cnrm.cloud.google.com/project-id: <project-id>
spec:
  resourceID: _Default
  destination:
    loggingLogBucketRef:
      external: logging.googleapis.com/projects/<project-id>/locations/global/buckets/_Default
  # TODO(human): replace with the exact live `filter` from logging.googleapis.com/v2/projects/<p>/sinks/_Default; NEVER omit spec.filter.
  filter: >-
    NOT LOG_ID("cloudaudit.googleapis.com/activity")
    AND NOT LOG_ID("externalaudit.googleapis.com/activity")
    AND NOT LOG_ID("cloudaudit.googleapis.com/system_event")
    AND NOT LOG_ID("externalaudit.googleapis.com/system_event")
    AND NOT LOG_ID("cloudaudit.googleapis.com/access_transparency")
    AND NOT LOG_ID("externalaudit.googleapis.com/access_transparency")
  # TODO(human): preserve every existing `exclusions[]` entry from the live _Default sink before appending the entry below.
  exclusions:
    - name: exclude-noisy-debug-logs
      description: Exclude high-volume DEBUG container logs from billing spike mitigation.
      disabled: false
      filter: >-
        resource.type="k8s_container"
        AND resource.labels.namespace_name="<namespace>"
        AND resource.labels.container_name="<container>"
        AND severity="DEBUG"
        AND NOT logName:"cloudaudit.googleapis.com"
```

Terraform alternative (`google_logging_project_exclusion`):

```hcl
resource "google_logging_project_exclusion" "exclude_noisy_debug_logs" {
  name        = "exclude-noisy-debug-logs"
  project     = var.project_id
  description = "Exclude high-volume DEBUG container logs from billing spike mitigation."
  filter      = "resource.type=\"k8s_container\" AND resource.labels.namespace_name=\"<namespace>\" AND severity=\"DEBUG\" AND NOT logName:\"cloudaudit.googleapis.com\""
}
```

## 2. GMP High-Cardinality Metrics and Scrape Intervals

### Detection

- Inspect `PodMonitoring` and `ClusterPodMonitoring` objects (`monitoring.googleapis.com/v1`)
  using `agentic.fleet_query k8s` for tight `endpoints[].interval` (such as `15s`
  or `10s`) and missing `metricRelabeling`.
- Report which selectors, ports and collector configurations were checked.
  No matching job rules out that direct path only, not other collectors, pushed
  metrics, platform metrics or billed samples. Two jobs matching one Pod do
  not prove or disprove duplicate ingestion. Compare metric families, labels
  and retained samples from each source before retiring either monitor.
- Query PromQL via `monitoring.googleapis.com/v1/projects/<p>/location/global/prometheus/api/v1/query`:
  - Top metrics by series count: `topk(20, count by (__name__) ({__name__=~".+"}))`
  - Samples per scrape: `topk(20, scrape_samples_scraped)`
  - High-cardinality label suspects: `user_id`, `request_id`, `trace_id`,
    `session_id`, `correlation_id`, `client_ip`, `pod_ip`, unbounded UUIDs, and
    raw unnormalized URL paths or query strings.
- Check whether any alert policy, SLO, or recording rule references the metric or
  label before dropping it. Also check `rate()`/`increase()` windows before
  widening scrape intervals (keep `rate()` window >= `4 * interval`, e.g., at
  least `4m` or `5m` for a `60s` scrape interval).

### Pricing (Always Compute with `agentic.fleet_query analyze`)

- Public GMP list-price sample tiers (us-central1 reference benchmark; check
  region multipliers, live Cloud Billing Catalog SKUs, or billing export when
  available):
  - `0` to `50B` samples/month: `$0.06` per million samples
  - `50B` to `250B` samples/month: `$0.04` per million samples
  - Over `250B` samples/month: `$0.03` per million samples
- Compute tiered monthly cost and reduction via `analyze` (do not multiply in
  your head):
  - `monthly_millions = samples_per_day_millions * days_per_month` (default 30;
    also note if 30.42 is used).
  - At fixed targets the interval ratio models scheduled attempts only. Check
    target health, retained samples per scrape (including scrape health metrics),
    measurement windows and billing tiers before modeling savings. Separate
    measured inputs from assumptions and unrelated push traffic. Leave actual
    cost unknown without billing evidence.
  - Interval-only multiplier: `new_ratio = old_interval_s / new_interval_s`
    (`15s -> 60s` is `0.25`, a 75% reduction; `15s -> 30s` is `0.50`, a 50% reduction).
  - When dropping unbounded labels (`user_id`, `request_id`), state the exact
    post-drop cardinality reduction assumption if observed series count without
    the label is not provided (mark unmeasured post-drop count as an assumption
    or compute separate interval-only vs label-drop estimates).

### GitOps `PodMonitoring` Patch

```yaml
apiVersion: monitoring.googleapis.com/v1
kind: PodMonitoring
metadata:
  name: <name>
  namespace: <namespace>
spec:
  selector:
    matchLabels:
      app: <app>
  endpoints:
    - port: metrics
      interval: 60s
      metricRelabeling:
        - action: labeldrop
          regex: "(user_id|request_id|trace_id|session_id)"
```

Use `action: drop` on `sourceLabels: [__name__]` for unused histogram buckets or
noisy debug metrics after confirming no alert or dashboard depends on them.
