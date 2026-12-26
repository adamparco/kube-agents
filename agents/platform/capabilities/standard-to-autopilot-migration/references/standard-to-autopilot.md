# GKE Standard to Autopilot Migration Reference

Translate GKE Standard workload manifests for GKE Autopilot (or Autopilot-mode ComputeClasses on GKE `1.33.1-gke.1107000+`), preserving legacy Standard pools/clusters in phase 1 and flagging hard blockers honestly.

## Decide what can safely run in parallel

Use the relevant checks even for a short read-only answer. Keep the original workload available for recovery. The traffic shifts in section 4 assume stateless replicas; they cannot transfer ownership of writes or scheduled work.

- **Single writer:** Trace the claim, access mode, storage topology, update strategy and termination grace. `ReadWriteOnce` limits writable attachment to one node, not one Pod. A PVC doesn't move between clusters. Pilot only against an isolated copy without production side effects. For cutover, fence and quiesce source writers, flush, allow graceful shutdown and verify detachment before disk reuse. Verify the transfer and test restore and failback before accepting target writes. A snapshot alone proves neither. The simple return point ends at the first new write. After that, fence the target and reconcile its writes before reopening the source.
- **Scheduled work:** Read the schedule, duration, active Jobs and concurrency policy. Omitted means `Allow`; `Forbid` applies only within one CronJob, not across clusters. Overlap alone doesn't prove duplicate effects. Stage the target suspended (`spec.suspend: true`). Suspend the source through its reconciler and confirm the pause **before** draining active Jobs and retries. Suspension doesn't stop running Jobs. Reconcile missed ticks and possible catch-up on resume (`startingDeadlineSeconds`) against completed work. Use an idempotency key per scheduled run. Enable only one scheduler; reverse this sequence for rollback.

## 1. Live Cluster Readiness Scan

When a live GKE cluster is in scope, run the existing read-only scanner before drafting changes (never fabricate scan results):

```bash
python3 /opt/data/profiles/platform/skills/fleet-audit/scripts/autopilot_migration_scan.py \
  --project <project> \
  --cluster <cluster> \
  --location <location> \
  --output /tmp/autopilot-scan.json
```

Pass `--non-bursting` when evaluating a non-bursting Autopilot target (`250m` CPU floor, `250m` step rounding, `requests == limits`).

Cluster-level blockers checked by the scanner:

| Condition                                                      | Impact                                                               | Migration Path                                                                                 |
| -------------------------------------------------------------- | -------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| `ipAllocationPolicy.useIpAliases` is not `true` (routes-based) | Blocks Autopilot and Autopilot-mode ComputeClasses.                  | Dual-cluster migration into a new VPC-native Autopilot cluster (recreate required).            |
| `releaseChannel.channel == "EXTENDED"`                         | Blocks Autopilot and Autopilot-mode ComputeClasses.                  | Switch channel (where eligible) or migrate to a new Autopilot cluster on Rapid/Regular/Stable. |
| Control plane below `1.33.1-gke.1107000`                       | Blocks Autopilot-mode ComputeClasses (dual-pool in-place migration). | Upgrade control plane first, or use a dual-cluster migration to Autopilot.                     |

A PDB's `maxUnavailable` is a ceiling, not an eviction permit. Before a voluntary eviction, match selectors and check fresh `status.observedGeneration`, `currentHealthy`, `desiredHealthy` and `disruptionsAllowed`. Git alone or stale status leaves allowance unknown. At zero, hold only eviction-dependent steps such as drains. A healthy workload with PDB `maxUnavailable: 0` can stay at zero indefinitely. A Deployment rollout is separate: check its own `maxUnavailable` and `maxSurge`, scheduling and quota headroom for surge and terminating Pods, and replacement readiness before counting on uninterrupted service.

## 2. Resource Request Ratios and Minimums

For general-purpose Autopilot pods, keep every container's CPU-to-memory request ratio inside `1:1` to `1:6.5` (`1.0 <= memory_GiB / cpu_cores <= 6.5`). Note: Autopilot enforces ratios at the pod level, and the `autopilot_ratio` verification invariant checks every container individually, so keep **every container** inside `1:1` to `1:6.5`.

### Conversion Math

- **Memory-heavy (`memory_GiB / cpu_cores > 6.5`):** Raise CPU request; **do not reduce memory** without p95 working-set evidence (lowering memory risks OOMKill).
  - Minimum CPU: `ceil((memory_GiB / 6.5) * 1000)` millicores.
  - Round **up** to the target increment (`50m` tidy step on bursting targets, or `250m` on non-bursting targets).
  - Example: `100m` CPU / `4Gi` memory (`1:40`) -> `4 / 6.5 = 0.61538` cores -> `616m` raw minimum. Round up to **`650m`** (`4 / 0.65 = 6.15`, valid!) on bursting targets, or **`750m`** (`4 / 0.75 = 5.33`, valid!) on non-bursting targets. Warning: `600m` (`1:6.67`) and `615m` (`1:6.504`) both **fail**.
- **CPU-heavy (`memory_GiB / cpu_cores < 1.0`):** Raise memory request to at least `ceil(cpu_cores * 1024)` MiB (for example, `2000m` CPU / `512Mi` memory -> raise memory to `2Gi`).
- **Keep `limits >= requests`:** Whenever raising `requests.cpu` or `requests.memory`, check `limits` and raise them to at least the new request (Kubernetes rejects `requests > limits`). On non-bursting targets, set `limits == requests` (`Guaranteed` QoS) and flag the removal of burst headroom.

### Target Floors

| Target Mode                                                                         | CPU Floor / Step                                                       | Memory Floor                                    | Ephemeral Storage Floor | Bursting (`limits > requests`) |
| ----------------------------------------------------------------------------------- | ---------------------------------------------------------------------- | ----------------------------------------------- | ----------------------- | ------------------------------ |
| Bursting (Autopilot `1.30.2-gke.1394000+` cgroupv2, or Autopilot-mode ComputeClass) | `50m` floor (no mandatory `250m` step; round to `50m` for readability) | `52Mi` (must also satisfy `1:1`..`1:6.5` ratio) | `10Mi`                  | Preserved (`Burstable` QoS)    |
| Non-bursting (`--non-bursting`)                                                     | `250m` floor, `250m` step (`max(250, ceil(m/250)*250)`)                | `512Mi`                                         | `10Mi`                  | Removed (`limits == requests`) |

If a workload targets a specific Autopilot ComputeClass (`Scale-Out` `1:1`..`1:4`, `Balanced`, `Performance`, `Accelerator`), apply that class's documented ratio and minimums and verify via the `gke-compute-classes` skill.

For unsized workloads, don't price missing requests as zero or quote a default as the admitted size. Check target defaults, admission adjustments, effective Pod requests, observed usage and the class's Pod- or node-based billing before sign-off. Include Job templates and recheck memory limits against raised floors.

Report the billed request delta clearly (for example, `100m -> 650m` adds `+550m` CPU per replica). When estimating the monthly USD delta, price the **full proposed** resources and **full current** resources in parallel and subtract in `agentic.fleet_query analyze` (for example, `python3 -m agentic.fleet_query price --cpu-cores 0.65 --memory-gib 4 --mode autopilot --region <region> --offline` minus `--cpu-cores 0.10 --memory-gib 4`, using `--mode standard` or `--mode autopilot` as appropriate for the baseline). **Do not** pass `--cpu-cores <delta> --memory-gib 0 --mode autopilot`: the Autopilot `1:1` ratio floor silently pads `0` GiB of memory up to `<delta>` GiB and overestimates a CPU-only delta.

## 3. Workload Compatibility Classification

| Feature / Field                                                                                               | Bucket              | Action / Alternative                                                                                                                                                                                                                                           |
| ------------------------------------------------------------------------------------------------------------- | ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Skewed CPU:memory ratio (`< 1:1` or `> 1:6.5`)                                                                | `auto-translatable` | Raise CPU (memory-heavy) or memory (CPU-heavy) into `1:1`..`1:6.5`; raise `limits` if `requests > limits`.                                                                                                                                                     |
| Standard-only `nodeSelector` or `nodeAffinity` (e.g., `cloud.google.com/gke-nodepool`) on stateless workload  | `auto-translatable` | Remove node-pool pin or replace with `cloud.google.com/compute-class` (keep as `manual-review` if tied to GPUs, local SSD, reservations, or CUDs).                                                                                                             |
| Read-only `hostPath` under `/var/log` (`readOnly: true`)                                                      | `auto-translatable` | Supported by Autopilot; keep read-only flag explicit.                                                                                                                                                                                                          |
| Safe `sysctls` (`kernel.shm_rmid_forced`, `net.ipv4.ip_local_port_range`, `net.ipv4.tcp_keepalive_*`, etc.)   | `auto-translatable` | Supported by Autopilot.                                                                                                                                                                                                                                        |
| `hostPath` used solely for ephemeral scratch (clearly non-host state)                                         | `manual-review`     | Confirm no host-level data is shared, then replace with `emptyDir`.                                                                                                                                                                                            |
| Missing requests (`BestEffort` QoS)                                                                           | `manual-review`     | Add explicit requests meeting Autopilot floors and ratio; note lack of observed usage metrics and mark `# TODO(human):`.                                                                                                                                       |
| Non-privileged user `DaemonSet`                                                                               | `manual-review`     | Supported on Autopilot, though evaluate replacing with managed Cloud Ops Agent or Managed Prometheus where equivalent.                                                                                                                                         |
| Standalone `Pod` without `ownerReferences`                                                                    | `manual-review`     | Convert to `Deployment`, `Job`, or `CronJob` because Autopilot manages node lifecycle and evictions automatically.                                                                                                                                             |
| Non-privileged `runAsUser: 0`                                                                                 | `manual-review`     | Admitted by Autopilot; recommend hardening to non-root when feasible.                                                                                                                                                                                          |
| `privileged: true` (container, initContainer, or ephemeralContainer)                                          | `unsupported`       | **Hard blocker.** Do NOT silently set `privileged: false` and break the agent. Check for an Autopilot-approved partner `WorkloadAllowlist`, switch to a managed service (Cloud Logging/Ops Agent, GMP, Dataplane V2), or keep on a Standard node pool/cluster. |
| `hostPath` outside `/var/log` (e.g., `/var/run`, `/etc`, `/proc`, `/sys`, `/lib/modules`) or mounted writable | `unsupported`       | **Hard blocker.** Do NOT silently drop the mount. Replace with CSI/managed equivalent or keep on Standard.                                                                                                                                                     |
| `hostNetwork: true`, `hostPID: true`, `hostIPC: true`                                                         | `unsupported`       | **Hard blocker.** Autopilot denies host namespaces for general workloads. Keep on Standard or replace with a managed/allowlisted alternative.                                                                                                                  |
| Kernel module loading, custom host tuning, or unsafe `sysctls`                                                | `unsupported`       | **Hard blocker.** Keep on Standard or move to a managed GKE feature.                                                                                                                                                                                           |
| Disallowed Linux capabilities (`ALL`, `SYS_ADMIN`, `NET_ADMIN`, `SYS_PTRACE`)                                 | `unsupported`       | **Hard blocker** unless the container actually works without them or with a narrower Autopilot-permitted capability (verify before editing; never strip blindly).                                                                                              |

**Rule for blocked workloads:** Leave hard-blocker `DaemonSet` or `Deployment` manifests untouched (do not modify them into broken pods). If migrating on a dual-pool cluster (Standard + Autopilot-mode ComputeClass), note that a `DaemonSet` blocked by Autopilot admission should carry `nodeAffinity` excluding Autopilot nodes or remain scoped to Standard node pools so it does not generate continuous failed-create events.

## 4. Staged Migration Topologies and Rollback

### Option A: Dual-Pool via Autopilot-Mode ComputeClass (Same Cluster)

Requires VPC-native networking, non-Extended release channel, and control plane `>= 1.33.1-gke.1107000`.

`nodePoolAutoCreation.enabled` does not select Autopilot. Check `spec.autopilot.enabled`, ordered machine/Spot priorities, on-demand fallback and `whenUnsatisfiable` (including `DoNotScaleUp`). Keep the current class. Review a separate supported Autopilot class; copied priorities or a healthy class don't establish equivalent placement or cost. Test admission and canary placement under Spot scarcity, including the final fallback and exhausted tiers. Compare on-demand costs before promising parity. Verify actual consumers separately.

1. **Phase 0:** Verify cluster meets prerequisites (`autopilot_migration_scan.py`).
2. **Phase 1 PR:** Add the Autopilot-mode `ComputeClass` manifest (leaving existing Standard node pools untouched). Update ready workloads (or create canary copies) with adjusted Autopilot-compliant requests and `nodeSelector` targeting the ComputeClass. Leave hard blockers pinned to Standard pools.
3. **Verify:** Check rollout headroom and confirm canary pods schedule and reach `Ready`. Check for Autopilot admission rejections, OOMKills, resource usage and latency. Recheck live PDB allowance before any drain.
4. **Cutover:** Shift remaining ready workloads in waves (canary -> non-prod -> prod).
5. **Rollback:** Verify Standard capacity first. Revert the `nodeSelector` (and optional request change) in Git and confirm scheduling, readiness and client success.
6. **Phase 2 cleanup (separate PR after soak):** Once zero workloads remain on the legacy Standard pool (and any hard blockers are retired or replaced), cordon, drain, and delete the legacy pool.

### Option B: Dual-Cluster (New Autopilot Cluster)

Required for routes-based clusters, Extended channel clusters, or full cluster-level Autopilot adoption.

1. **Phase 0:** Provision a new VPC-native Autopilot cluster alongside the existing Standard cluster (matching VPC, IAM/WIF, KMS, DNS, and egress/firewall policy).
2. **Phase 1 PR:** Add a new GitOps environment/cluster overlay for the Autopilot cluster containing the migrated, ratio-compliant manifests for ready workloads. Keep the Standard cluster overlay untouched. Keep hard blockers on Standard until replaced.
3. **Verify:** Confirm pods reach `Ready`, run synthetic smoke tests against the Autopilot endpoint, and confirm logs/metrics/traces flow.
4. **Cutover:** Shift traffic gradually via DNS weights, Multi-Cluster Gateway, or service mesh (for example, 5% -> 25% -> 50% -> 100%).
5. **Rollback:** Shift traffic weight back to 0% Autopilot (100% Standard cluster).
6. **Phase 2 cleanup (separate PR after soak):** Decommission the legacy Standard cluster only after soak completes and all blockers are resolved.

## 5. Self-Verification

Run `agentic.verify check` using `standard-to-autopilot-migration/capability.yaml` (which enforces `no_secret_values`, `no_privileged`, `pdb_allows_disruption`, and `autopilot_ratio` `1.0..6.5`). Confirm every modified container passes `autopilot_ratio` and `requests <= limits`.
