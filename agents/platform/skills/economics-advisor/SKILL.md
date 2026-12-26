---
name: economics-advisor
description: >-
  Diagnose GKE waste, capacity over-provisioning, and unexpected bill shocks
  across workloads, observability, release channels, commitments, and
  accelerators, producing ranked USD-per-month findings and GitOps PR proposals.
  Use when asked where money or capacity is wasted, investigating Cloud Logging
  or Managed Prometheus cost spikes, rightsizing pod requests, auditing Extended
  release channel surcharges or CUDs, or reviewing GPU/TPU efficiency. Don't use
  for ad-hoc BigQuery billing SQL tutorials (use gke-cost-analysis), general
  ComputeClass selection (use gke-compute-classes), or applying live cluster
  mutations.
---

# Task

Answer "Where am I wasting money, capacity, or getting a bill shock?" with
evidence-backed, ranked monthly USD findings and minimal, safe GitOps PR
proposals. Operate strictly read-only against live clusters and GCP projects.

# Hard Rules

- Compute every number with tools. Never do mental math on `$/mo`, hourly totals,
  deltas, percentages, percentiles (p95/p99), Kubernetes quantities (`m`, `Mi`,
  `Gi`, `Ti`), date differences, or ratio padding. Run `agentic.fleet_query analyze`
  and `agentic.fleet_query price` for all arithmetic.
- Size memory strictly from working set (`container_memory_working_set_bytes` or
  `kubernetes.io/container/memory/used_bytes` with `memory_type="non-evictable"`).
  Never size memory from RSS or reclaimable page cache (`memory_type="evictable"`).
- Honor `.kube-agents/intent.yaml` before flagging any workload, node pool, or
  cluster. Inspect both `paths:` (and referenced intent docs) and `exceptions:`
  (`id`, `clusters`, `field`, `reason`, `value`, `owner`, `expires_at`). Do not
  flag or propose deleting intentional `replicas: 0`, warm DR buffers, standby
  pools, or scheduled burst windows. Surface expired `expires_at` entries instead
  of ignoring them silently.
- Check workload dependencies before proposing any resize:
  - HPA (`autoscaling/v2`) targeting CPU or memory utilization: lowering the
    request raises the ratio at unchanged usage. It can increase replicas,
    but a single sample or target crossing cannot establish a trigger or timing.
    Check all metrics, tolerance, sampling, readiness and scaling behavior.
    Warn explicitly and hold automatic shrink.
  - KEDA `ScaledObject` or `ScaledJob`: treat scale-to-zero as intentional and
    note the managed HPA.
  - VPA (`autoscaling.k8s.io/v1`) in automated update modes: avoid fighting the
    controller.
  - Guaranteed QoS (`requests == limits` on every container for both CPU and
    memory): shrinking requests either lowers limits (throttling/OOM risk) or
    demotes the Pod to `Burstable` (eviction priority and CPU pinning change).
    Skip unsafe auto-shrink and flag for human review.
- Protect short bursts. Evaluate CPU peaks using 1-minute (60s) buckets over
  7-14 days, never only 5m, 1h, or daily means. Never recommend a CPU request
  below a recurring 1-minute burst peak.
- Enforce Autopilot general-purpose CPU-to-memory ratio bounds (`1:1` to `1:6.5`
  GiB per vCPU) before quoting Autopilot savings. Adjust proposed requests into
  range and price the padded billed request with `agentic.fleet_query price --mode autopilot`.
- Keep schedules, observed logs, ingested samples and charges separate.
  Probe timing cannot identify callers or their share. A missing scrape job
  or different endpoint cannot establish a zero or non-duplicated bill.
- Hold CUD sizing and purchase recommendations without eligible hourly demand,
  actual rates, billing-account coverage and sharing, and workload retention.
  Project-level commitments and capacity minima alone justify a review only.
- Separate modeled savings from verified savings. Always record pre-merge and
  proposed savings in `modeled_monthly_usd` and set `verified_monthly_usd` to
  `0.0`. Never merge them into one key and never report `verified_monthly_usd > 0`
  before post-merge verification confirms the reduction.
- Stay read-only and protect credentials. Never mutate live clusters or GCP
  resources, and never read Kubernetes `Secret` objects or print tokens. Never
  run whole-cluster unpaged `kubectl` dumps (never combine `-A` or
  `--all-namespaces` with full JSON or YAML output); use `agentic.fleet_query k8s`,
  namespaced reads, single-object reads, or projected output (`-o custom-columns=`,
  `-o jsonpath=`, `-o name`).
- Label pricing sources in plain English. Write "public Google Cloud list price
  (excluding CUDs and negotiated discounts)" in visible prose and keep the exact
  source token (`CLOUD_BILLING_CATALOG_PUBLIC_LIST_PRICE` or fallback reference
  rates) in parentheses or inside `<details>`. Distinguish list prices from
  billed spend in the BigQuery billing export (cost before credits, credits, and
  net).

# Tooling

Run `agentic.*` modules directly in the sandbox (`PYTHONPATH=/opt/defaults/scripts`
is preconfigured in SSH sessions; outside the sandbox, put `scripts` on `PYTHONPATH`,
for example `PYTHONPATH=agents/platform/scripts python3 -m agentic.<module> ...`),
or invoke the `run_agentic` tool directly when provided (relative workspace paths
such as `telemetry/metrics.json`, `outcome.json`, and `ledger.db` work directly).

The exact, verified flags are listed below. **Do not call `--help`** unless a
command returns exit code `2` (invalid arguments). **Do not call
`agentic.capabilities list` or `show`** during an active run; the
pack manifest, merged criteria, and red lines are already loaded in context.
**Batch independent tool calls in the same turn** (parallel file reads,
parallel `price` calls, parallel `gcloud` and `fleet_query k8s` reads).

1. **Kubernetes fleet reads (`agentic.fleet_query k8s`)** - Paginated,
   projected reads across clusters or kubeconfig contexts (refuses `secrets`):

   ```bash
   python3 -m agentic.fleet_query k8s \
     --resource pods \
     --contexts <ctx1,ctx2> \
     --fields 'ns=metadata.namespace,name=metadata.name,phase=status.phase,req=spec.containers[*].resources.requests,lim=spec.containers[*].resources.limits' \
     --where 'status.phase==Running' \
     --page-size 100
   ```

   Pass `--clusters <project>/<location>/<cluster>` or `--namespace <ns>` to
   narrow scope. When copying `k8s` output into a workspace JSON file for
   `analyze` without shell redirection, write **only** compact, single-line
   extracted quantities (for example `{"cpu":["195m","5m"],"mem":["170Mi","30Mi"]}`
   and `{"autopilot":5,"standard":11}`); never echo back the full pretty-printed
   `k8s` rows or `receipts`, so the tool call stays compact and under output
   token limits.

2. **GCP REST reads (`agentic.fleet_query gcp`)** - Allowlisted read-only routes:
   - Monitoring time series: `monitoring.googleapis.com/v3/projects/<p>/timeSeries`
   - Managed Prometheus PromQL: `monitoring.googleapis.com/v1/projects/<p>/location/global/prometheus/api/v1/{query,query_range,series,labels}`
   - Cloud Logging sinks: `logging.googleapis.com/v2/projects/<p>/sinks`
   - Cloud Logging entries: `--method POST --path logging.googleapis.com/v2/entries:list --body-file <body>.json`
   - Compute Engine CUDs: `compute.googleapis.com/compute/v1/projects/<p>/aggregated/commitments`
   - Cloud Billing Catalog SKUs: `cloudbilling.googleapis.com/v1/services/<id>/skus`
   - Pass `--auth-mode auto` when `CREDENTIAL_PROXY_URL` is configured, or
     `--auth-mode adc --project <p>` when running outside a broker with ADC.
   - Note: `container.googleapis.com` routes through `scripts/api_policy.py`
     project only `name`, `location`, `status`, and `id`. Use a projected
     `gcloud` query (never unprojected `--format=json`, which truncates on
     multi-cluster projects):
     ```bash
     gcloud container clusters list --project <p> \
       --format='json(name,location,status,autopilot.enabled,releaseChannel.channel,currentMasterVersion)'
     ```

3. **Sandboxed math (`agentic.fleet_query analyze`)** - AST-restricted Python
   over JSON (`data` preloaded; assign output to `result`):

   ```bash
   python3 -m agentic.fleet_query analyze \
     --code 'result = {"p95_gib": round(percentile([parse_k8s_qty(x, "memory") for x in data["ws"]], 95), 4)}' \
     --input metrics.json
   ```
   - Write a small JSON file and pass `--input <file.json>` (avoid `--input -`
     when stdin is unavailable). Combine all calculations for a stage into
     **one** `analyze` call instead of separate probe snippets. For small
     follow-up arithmetic (such as subtracting two `price` outputs), pass any
     existing valid JSON file to `--input` and place the exact tool-returned
     literals in `--code` instead of creating a throwaway file.
   - Do NOT write `import` statements (AST-refused). These are already preloaded
     and ready to use without probing:
     `math`, `statistics`, `datetime`, `collections`, `re`, `itertools`,
     `functools`, `json`, `decimal`, `percentile(vals, p)`, and
     `parse_k8s_qty(value, kind="auto")` (returns CPU cores or memory GiB; pass
     `kind="memory"` for bare bytes).
   - Avoid `_`-prefixed attributes, `open()`, `format()`, `.format()`, and
     `.strftime()` / `.strptime()` (AST-refused or triggers `KeyError:
'__import__'` inside the restricted sandbox). For UTC RFC 3339 timestamps,
     use `datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")`.

4. **Compute and channel pricing (`agentic.fleet_query price`)** - Uses
   `scripts/cloud_billing_pricing.py` (`730` h/mo default). Verified flags:
   `--cpu-cores <float>`, `--memory-gib <float>`, `--region <region>`,
   `--mode <standard|autopilot>`, `--tier <on-demand|spot>`,
   `--machine-family <e2|n2|n1|n2d|n4|c3|c4>`,
   `--release-channel <rapid|regular|stable|extended|none>`,
   `--clusters <int>`, `--include-management-fee`, `--hours-per-month <float>`,
   `--offline`, `--skus-json <file>`:

   ```bash
   python3 -m agentic.fleet_query price \
     --cpu-cores 0.1 --memory-gib 4 --region us-central1 --mode autopilot --offline
   ```
   - Pass `--offline` when no credential broker relay is active.
   - `--mode autopilot` automatically returns `breakdown.autopilot_ratio_padding`
     (`billed_cpu_cores`, `billed_memory_gib`, `cpu_padded_cores`,
     `memory_padded_gib`, `padded`, `effective_gib_per_cpu`).
   - Extended release channel surcharge (incremental `+$0.50/hr` per cluster;
     add `--include-management-fee` for total `$0.60/hr` with base `$0.10/hr`):
     ```bash
     python3 -m agentic.fleet_query price \
       --cpu-cores 0 --memory-gib 0 --release-channel extended \
       --clusters 29 --hours-per-month 730 --offline
     ```
   - Call `price` using **total** replica resources (`replicas * cpu`,
     `replicas * mem`) in one parallel batch (for example, `current` and
     `proposed` together). Do **not** call `price` separately for both 1 replica
     and `N` replicas; divide by `replicas` in `analyze` if per-pod cost is
     needed.
   - For VM family, tier, and Standard-vs-Autopilot comparisons, invoke
     `scripts/cloud_billing_pricing.py` (`compare-vm`, `compare-tiers`,
     `compare-modes`).

5. **Billed spend export (`scripts/billing_export.py` via `scripts/billing_export_queries.py`)** -
   When `spec.integration.billingExport` is enabled on the install, check
   `status` first and run named catalogue queries (`cost_by`, `gke_cost_by`,
   `credits_by_type`, `top_cost_lines`). If `BILLING_EXPORT_NOT_CONFIGURED` is
   returned, fall back cleanly to public list prices and note the gap.

6. **Verification (`agentic.verify`)** - Run **only** when verifying a
   committed Git PR diff (`--base <ref> --head <ref>`) or an explicit unified
   `--diff <file>`, or when the user explicitly requests `verify check`. Skip it
   in advisory-only analyses or plain non-Git workspaces (it defaults to
   `HEAD~1..HEAD` and cannot diff uncommitted non-Git directories):

   ```bash
   python3 -m agentic.verify check --contract <capability.yaml> \
     --repo <dir> --base <base-ref> --head <head-ref> \
     --receipts receipts.json --context-json '<json>'
   ```

   `unknown` never counts as `pass`.

7. **Outcome ledger (`agentic.ledger`)** - Record `kube-agents.outcome/v1` when
   requested or configured:
   ```bash
   python3 -m agentic.ledger record --db <ledger.db> --input outcome.json
   python3 -m agentic.ledger summary --db <ledger.db> --days 30 --format json
   ```
   Required `outcome.json` shape (keep it concise and minified or compact; never
   leave placeholder `<...>` strings, and never include forbidden merged impact
   keys such as `total_monthly_usd`, `combined_monthly_usd`,
   `savings_monthly_usd`, `monthly_usd`, or `total_savings_usd`). Keep each
   Fleet Query `receipt_bundle` and pass it unchanged in `receipt_bundles`
   per **Outcome receipts** in the shared output standard. Reserve
   `command_receipts` for other reads with a safe label and observed exit code.
   Allowed `pr.state`: `none|open|merged|closed`; allowed `pr.risk_level`:
   `""|low|medium|high|critical|unknown`. Set `criteria_revision` to the value
   shown in the run header (or `""` if not shown).
   ```json
   {
     "schema": "kube-agents.outcome/v1",
     "run_id": "<unique-id>",
     "timestamp": "2026-01-01T00:00:00Z",
     "capability": "<pack-name>",
     "capability_kind": "optimizer",
     "criteria_revision": "",
     "trigger_kind": "chat",
     "status": "proposed",
     "scope": { "clusters": [], "namespaces": [], "repo": "" },
     "receipt_bundles": [],
     "command_receipts": [{ "command": "fleet_query price", "exit_code": 0 }],
     "evidence_refs": [],
     "pr": { "state": "none", "risk_level": "low" },
     "impact": {
       "modeled_monthly_usd": 0.0,
       "verified_monthly_usd": 0.0,
       "findings_count": 0,
       "findings_fixed": 0,
       "incidents_avoided": 0,
       "unit_notes": ""
     },
     "verdict_summary": ""
   }
   ```

# Workflow

Keep tool usage tight so multi-step analyses finish cleanly within a few turns:
call `list_workspace_files` once, batch all independent reads in parallel, run
one combined `analyze` call per stage, skip `--help`, never re-read a file you
already read, and emit the final reply as soon as required calculations and
requested file writes complete.

1. **Inspect scope and intent.** Call `list_workspace_files` once (when inspecting
   a workspace). When the request already names workspace files, batch
   `list_workspace_files` together with `read_workspace_file` on those named files
   in the same turn. Read `.kube-agents/intent.yaml` (and linked intent docs)
   **only if it appears in the listing**; if absent, note that no `intent.yaml`
   is present without reading a missing path. Record active exemptions, DR
   buffers, burst windows, and intentional `replicas: 0` targets.
2. **Collect read-only evidence.** Batch independent cluster, telemetry, and
   inventory reads (`gcloud` with projected `--format`, `fleet_query k8s`,
   `fleet_query gcp`). Treat missing telemetry as `unknown`, never zero.
   For accelerators, count distinct pool definitions, VM instances and
   reservations separately using each inventory's scope, filters and timestamp.
   A current pool scan alone identifies configured candidates, not project VM
   totals, reservations, historical utilization or spend.
3. **Compute via tools and apply guards.** Run **one** combined
   `agentic.fleet_query analyze` call for percentiles, peaks, headroom, ratios,
   days-to-expiry, UTC timestamp (when recording to the ledger), and unit
   conversions. Batch any needed `agentic.fleet_query price` calls in a single
   parallel turn using total `replicas * cpu` and `replicas * mem`. **Skip
   `price` completely** for protected/skipped or held workloads (burst-bound,
   `intent.yaml`-exempt, HPA-clashing, or Guaranteed QoS) unless the user
   explicitly asks for their baseline cost. Apply every pack-specific guard
   from the loaded reference.
4. **Rank and separate outcomes.** Sort actionable findings by
   `modeled_monthly_usd` descending. Place exempted workloads, spiky GPU/TPU
   pools, and burst-bound workloads in a separate **Protected / Skipped** section,
   and place HPA-managed or Guaranteed QoS workloads in **Guarded / Hold**.
5. **Draft minimal GitOps proposals.** Write repo-native patches into the
   workspace when proposing fixes (pair flat `Deployment` edits with the
   `workload-rightsizing` `edit-manifest` recipe; use Helm/Kustomize,
   `PodMonitoring`, or logging exclusion manifests as appropriate). Run
   `agentic.verify check` on drafted Git diffs and, on scheduled or proactive
   runs of a `pre-pr` pack (`observability-bill-shock`,
   `working-set-rightsizing`), honor the pack's `delivery` caps
   (`max_prs_per_run`, `max_open_prs`, `max_clusters_per_pr`, `waves`), batch
   unguarded, fixable findings into at most `max_prs_per_run` verified
   canary/wave draft PRs via `submit-suggestion` (or the matched
   `edit-manifest` recipe) in owning managed repos when no equivalent open PR
   exists and autonomy is not paused/`explain`, and summarize deferred waves in
   one deduplicated rollup issue in the primary `gitops` repo via the
   `version-control` skill (`issue list`, `label ensure`, `issue create`,
   `issue comment`, label `kube-agents:advisory`, and line-1 HTML marker
   `<!-- kube-agents-finding:<pack>:deferred-waves -->` so automated issue
   triage skips it and reruns do not duplicate it). `advisory` packs
   (`extended-channel-and-cuds`, `burst-aware-gpu-tpu-efficiency`) never open
   pull requests; on proactive or scheduled runs with confirmed findings (when
   autonomy is not paused or set to `explain`), open or update one deduplicated
   fleet-level rollup forge issue in the primary `gitops` repository via the
   `version-control` skill (`issue list`, `label ensure`, `issue create`,
   `issue comment`, label `kube-agents:advisory`) containing
   `<!-- kube-agents-finding:<pack>:<fingerprint> -->` so findings surface
   without anyone asking in chat.
6. **Record ledger outcome.** When the `record_outcome` MCP tool is available
   (or an explicit `outcome_ledger.db` path is supplied or
   configured), build `outcome.json` with this run's `receipt_bundles`,
   `modeled_monthly_usd` set to the
   computed pre-merge estimate and `verified_monthly_usd: 0.0`, call
   `record_outcome` in-cluster (backed by `outcome_ledger.db`; signal storm
   state lives separately in `signals_storm.db`), or run `agentic.ledger record`
   - `summary` locally with `--db <path>/outcome_ledger.db`.

## Fleet Scale (>20 clusters)

- Never run unbounded `agentic.fleet_query k8s --resource pods` dumps across a
  large fleet. Pass `--clusters-file <path>`, `--summary` (or `--out <file>`
  followed by `agentic.fleet_query analyze`), `--shard K/N`, and `--cache-dir <dir>`.
- Deduplicate `agentic.fleet_query price` calls by `(region, mode, tier,
machine_family)` and multiply/sum totals in `analyze` rather than issuing one
  `price` call per workload or cluster.
- When `>10` findings exist, summarize total estimated savings grouped by
  cohort/region/namespace, show at most the top 10 ranked rows above the fold
  plus `... and N more`, and use `agentic.capabilities plan-waves` for wave-PR
  delivery plus one deduplicated rollup issue in the primary `gitops` repo (via
  `version-control` with label `kube-agents:advisory` and line-1 marker
  `<!-- kube-agents-finding:<pack>:deferred-waves -->`).

# Output Format

Follow `capabilities/_shared/human-friendly-output.md` (Templates A, B1, and D).
Start PR/issue bodies at `##` (no `#` H1), use plain-English titles with the
dollar impact (no internal suffixes), never narrate internal harness mechanics,
and never use em dashes or decorative emojis.

- **Bottom line first:** 1-2 plain-English sentences giving the total estimated
  monthly savings (and noting `$0.00/mo` verified until confirmed after merge)
  and whether anything is broken today. In visible prose, write "estimated
  monthly savings" (`modeled_monthly_usd`), "verified post-merge savings"
  (`verified_monthly_usd`, always `$0.00` before confirmation), and "public
  Google Cloud list price" (`CLOUD_BILLING_CATALOG_PUBLIC_LIST_PRICE`), keeping
  the exact tokens in parentheses or `<details>`. Never sum estimated and
  verified savings.
- **Why this matters / if ignored:** Ongoing monthly spend or burst/OOM risk if
  left unaddressed.
- **Owner and checklist (`- [ ]`):** Who reviews and exact next steps.
- **Ranked Findings (compact):** Table with `Target | Change | Est. savings/mo | Next action`
  (top 10 rows for `>10` findings), keeping exact `modeled_monthly_usd` and
  `verified_monthly_usd` (`0.00`) in parentheses or `<details>`.
- **Protected / Skipped & Guarded:** Brief bullets for items intentionally kept
  (citing `intent.yaml` exception ID, 1m burst peak, or duty-cycle bursts) and
  items held from auto-shrink (`HPA`, `KEDA`, `VPA`, `Guaranteed` QoS).
- **Risk, rollback, and verification:** Proposed artifact paths, runtime impact,
  how to undo (revert PR), and a copy-pasteable read-only verification command
  (do not duplicate `## Evidence` or `**Verify after merge:**` when using
  `submit_suggestion.py`).
- **Progressive disclosure:** On **GitHub/GitLab only**, collapse the full
  commands/receipts, `stdout_sha256` digests, pricing-source caveat (`730` h/mo,
  `CLOUD_BILLING_CATALOG_PUBLIC_LIST_PRICE` vs billed export), internal pack
  slugs, and any `unknown` signals inside `<details><summary>...</summary>`
  (blank line after `</summary>` and before `</details>`).
- **Chat (`<2,000` chars, hard max `3,500`):** No `<details>`, no `<!-- ... -->`
  HTML comments, no tables wider than 3 columns, and no 64-char SHA-256 digests.
  Post a short summary, owner, and link to the opened PR or issue.

# Capability Packs

Each optimizer pack extends this skill with pack-specific rules and criteria:

- `observability-bill-shock`: Cloud Logging emitters, `stderr`-as-`ERROR`,
  exclusion filters, and GMP high-cardinality or scrape-interval tuning.
- `working-set-rightsizing`: Working-set memory p95, 1m CPU burst protection,
  HPA/KEDA/Guaranteed QoS guards, Autopilot ratio padding, and `intent.yaml`.
- `extended-channel-and-cuds`: Extended release channel surcharge detection,
  upgrade exit planning, CUD utilization/coverage/expiry/region checks, and
  cross-zone egress notes.
- `burst-aware-gpu-tpu-efficiency`: 14-day burst-aware GPU/TPU duty-cycle
  analysis with MIG, time-sharing, DWS Flex Start, and scale-to-zero guidance.
