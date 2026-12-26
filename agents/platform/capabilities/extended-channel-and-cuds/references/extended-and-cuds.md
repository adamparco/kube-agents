# Extended Release Channel and CUDs Reference

Use this procedure with `economics-advisor` to quantify GKE Extended release
channel surcharges, plan safe upgrade exits, audit Committed Use Discounts
(CUDs), and flag cross-zone egress drivers.

## 1. Extended Release Channel Surcharge

### Fee Structure (Public List Price, 730 h/mo)

- Base GKE cluster management fee (Standard/Autopilot): `$0.10/cluster/hr`
  (`$73.00/cluster/mo` at `730` h/mo; excludes one free-tier credit where
  applicable).
- Extended release channel surcharge (during the extended-support window after a
  minor version passes its standard-support end date): `+$0.50/cluster/hr`
  (`$365.00/cluster/mo`).
- Combined total management fee during extended support: `$0.60/cluster/hr`
  (`$438.00/cluster/mo`), which is **6x** the base management fee.
- Note: Clusters enrolled in `EXTENDED` whose minor version is still inside
  standard support do not yet incur the surcharge, so flag them as upcoming
  exposure rather than active surcharge when version support status is known.

### Detection and Calculation

- Note that `agentic.fleet_query gcp` against `container.googleapis.com`
  projects only `name`, `location`, `status`, and `id` (`scripts/api_policy.py`).
  Always inspect live `releaseChannel.channel`, `autopilot.enabled`, and
  `currentMasterVersion` with a projected `gcloud` call (avoid unprojected
  `--format=json`, which truncates on large fleets):
  ```bash
  gcloud container clusters list --project <project> \
    --format='json(name,location,status,autopilot.enabled,releaseChannel.channel,currentMasterVersion)'
  ```
- Combine live cluster inventory with any provided fixture or multi-project
  inventory, keeping live and fixture counts clearly labeled (never fabricate
  clusters or double-count).
- Compute the exact surcharge using `agentic.fleet_query price` (and
  `agentic.fleet_query analyze` for combined breakdowns):
  ```bash
  # Incremental surcharge only (+$0.50/hr per cluster)
  python3 -m agentic.fleet_query price \
    --cpu-cores 0 --memory-gib 0 --release-channel extended \
    --clusters <N> --hours-per-month 730 --offline

  # Total management fee ($0.10/hr base + $0.50/hr surcharge = $0.60/hr)
  python3 -m agentic.fleet_query price \
    --cpu-cores 0 --memory-gib 0 --release-channel extended \
    --clusters <N> --include-management-fee --hours-per-month 730 --offline
  ```
- Report `modeled_monthly_usd` using the **incremental** surcharge saved by
  exiting extended support (`N * 0.50 * 730`), and report the total `$0.60/hr`
  cost alongside it clearly labeled. Keep `verified_monthly_usd = 0.0`.

### Upgrade Exit Plan

For each cluster on `EXTENDED`:

1. Check available minor versions with `gcloud container get-server-config --project <p> --location <loc>`.
2. Check `.kube-agents/intent.yaml` for pinned-version freeze exceptions.
3. Plan incremental minor-version upgrades (one minor version at a time) until
   reaching a version supported in `STABLE` or `REGULAR`.
4. Pre-upgrade checks: audit deprecated Kubernetes APIs, control-plane-to-node
   version skew, third-party operator/CRD compatibility, PodDisruptionBudgets,
   and surge upgrade settings (or Autopilot maintenance windows/exclusions).
5. Upgrade control plane first, then node pools (on Standard), then switch the
   cluster release channel in GitOps/Terraform (`release_channel.channel = "STABLE"`
   or `"REGULAR"`). Never leave IaC pointing back at `EXTENDED`.
6. Sequence lowest-risk / dev clusters first, then staging, then production.

## 2. Committed Use Discounts (CUDs)

### Read-Only Data Collection

- Regional resource-based commitments:
  - `agentic.fleet_query gcp --path compute.googleapis.com/compute/v1/projects/<p>/aggregated/commitments --project <p> --auth-mode auto`
    (use `--auth-mode adc` only outside the credential broker when explicitly authorized).
- Credits and spend (when billing export is enabled):
  - `billing_export_queries.py run credits_by_type --param from=<YYYY-MM-DD> --param to=<YYYY-MM-DD>`
  - Or use provided commitment/utilization/coverage fixture data.

A project commitment list describes only that project's resource commitments.
It cannot establish billing-account Flexible CUDs, cross-project sharing or
uncovered spend. Running capacity, Pod requests and list prices can support
an illustrative scenario, not a purchase recommendation. Aggregate credits
alone do not show hourly eligible usage or coverage.

### Four Audit Checks (Compute Every Metric via `analyze`)

1. **Expiry:** Compute `days_remaining = (end_date - as_of_date).days` with
   `analyze` (use `datetime.datetime.fromisoformat` or `datetime.date.fromisoformat`,
   no `import`).
   - `<= cud_expiry_critical_days` (default `14` days): **CRITICAL** (flag
     immediately, noting `autoRenew`, `plan`, and hourly/monthly renewal exposure).
   - `<= cud_expiry_warn_days` (default `30` days): **WARNING** (start renewal
     or rightsize review before expiry to avoid snapping back to on-demand rates).
2. **Utilization (`utilized / committed * 100`):**
   - Flag any active commitment below `cud_min_utilization_pct` (default `85%`).
   - Compute unused units (`committed - utilized`), utilization percentage, and
     wasted monthly USD (`unused_pct` or `unused_units * rate * 730`) via `analyze`.
   - Recommend checking whether billing-account CUD sharing is enabled, migrating
     eligible workloads into the region/family, or avoiding renewal at the full
     size (note existing Compute commitments generally cannot be canceled early).
3. **Coverage (`covered_usage / eligible_usage * 100`):**
   - Verify eligibility by SKU and commitment type, effective rates and
     hourly usage or spend net of existing billing-account coverage, sharing
     and applicable credits. Do not report zero coverage from a missing
     denominator, unavailable billing records or an empty project inventory.
   - If those inputs or term-length demand are unknown, hold purchase and
     sizing. Ask FinOps to verify them, not to buy if no commitment turns up.
     A modeled list-price discount is not verified or necessarily attainable.
   - For verified coverage below `cud_target_coverage_pct` (default `80%`),
     compare resource-based and Compute Flexible options. Model a conservative
     amount below the 30-to-90-day trough of **uncovered eligible** hourly
     demand, not provisioned capacity. Check seasonality, planned changes and
     exposure to unused commitment throughout the proposed term.
4. **Regional and Machine-Family Mismatch:**
   - Resource-based CUDs bind to one region and one machine family (e.g., `N2`
     vs `E2` vs `C3`). Cross-check commitment `region` and `type`/`resources`
     against live cluster locations and node-pool machine families. Flag orphan
     commitments in regions with zero matching workloads (noting that
     billing-account CUD sharing across projects in the same region can still
     consume them, so verify billing-account scope before labeling fully wasted).

## 3. Cross-Zone Egress Notes

- Public list-price benchmark for intra-region cross-zone VM/pod egress on GCP:
  `$0.01/GiB` (verify against billing export `cost_by` grouped by `sku` for
  `Network Inter Zone Egress` / `Intra-region` SKUs when enabled).
- Common GKE drivers and low-risk mitigations:
  - Regional cluster Services routing across zones: evaluate
    `trafficDistribution: PreferClose` (Kubernetes 1.31+) or Topology Aware
    Routing (`service.kubernetes.io/topology-mode: Auto`) where endpoints are
    balanced across zones.
  - Chatty east-west traffic (Kafka/Pub/Sub proxies, caches, gRPC fan-out,
    replicated databases): enable rack/zone-aware consumers and reads.
  - Never recommend collapsing a regional cluster to zonal without checking HA,
    SLA, and `.kube-agents/intent.yaml`.
