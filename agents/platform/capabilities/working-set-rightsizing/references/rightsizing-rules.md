# Working-Set Workload Rightsizing Reference

Use this procedure with `economics-advisor` to calculate safe CPU and memory
request recommendations without OOMKills, burst throttling, HPA thrashing, or
Autopilot padding surprises.

## 1. Check `.kube-agents/intent.yaml` First

Before flagging any workload as idle, over-provisioned, or a candidate for
deletion:

- Read `.kube-agents/intent.yaml` and any documentation paths listed under `paths:`.
- Inspect `exceptions:` entries (`id`, `clusters`, `field`, `reason`, `value`,
  `owner`, `expires_at`).
- **Active exemptions** (`expires_at` absent or in the future):
  - Skip and list under **Protected / Skipped**, citing the exception `id` and
    `reason`.
  - Never flag intentional `replicas: 0` Deployments/StatefulSets (such as
    staging environments, break-glass workers, or KEDA-scaled services) as idle
    waste or recommend deleting them.
  - Never shrink warm DR buffers or documented burst windows.
- **Expired exemptions** (`expires_at` in the past): Do not silently honor;
  flag the expired exception for renewal or review.

## 2. Check Workload Dependencies and QoS

Inspect `HorizontalPodAutoscaler` (`autoscaling/v2`), `ScaledObject` / `ScaledJob`
(`keda.sh/v1alpha1`), `VerticalPodAutoscaler` (`autoscaling.k8s.io/v1`), and
container `requests` vs `limits` before proposing any cut:

| Dependency                        | Detection                                                                                                           | Action                                                                                                                                                                                                                       |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| HPA on CPU or memory utilization  | `spec.scaleTargetRef` matches workload and metric `Resource` or `ContainerResource` with `target.type: Utilization` | Warn explicitly about the **HPA denominator clash**: at fixed usage a lower request raises utilization and can increase replica demand. Hold/skip automatic shrink; recommend coordinated request + HPA target review.       |
| KEDA `ScaledObject` / `ScaledJob` | `spec.scaleTargetRef` matches workload                                                                              | Treat `replicas: 0` as intentional scale-to-zero and respect the KEDA-managed HPA.                                                                                                                                           |
| VPA automated mode                | `updatePolicy.updateMode` in `Auto`, `Recreate`, `InPlaceOrRecreate`                                                | Do not emit conflicting manual request edits; defer to VPA or inspect its `resourcePolicy`.                                                                                                                                  |
| Guaranteed QoS                    | Every container in the Pod defines non-zero `requests.cpu == limits.cpu` and `requests.memory == limits.memory`     | **Skip unsafe auto-shrink.** Lowering `requests` alone demotes the Pod to `Burstable` (changing eviction priority and static CPU manager pinning); lowering `limits` too risks throttling or OOMKill. Flag for human review. |

For `Utilization`, `usage / target_fraction` models equality only. An absolute
`AverageValue` target does not use this denominator. Model CPU and memory
separately; the largest recommendation normally governs within replica bounds.
Compare `status.currentMetrics` and `desiredReplicas` with the input sample.
Check tolerance, missing samples, CPU startup readiness, reconciliation cadence
and `spec.behavior` before discussing likely changes. A single snapshot cannot
establish a hard threshold, immediate scale-up or safe reduction. Review both
metrics against historical demand before changing requests or HPA targets.

## 3. Working-Set Memory (Never RSS or Page Cache)

- Use **working-set (non-evictable)** memory over 7-14 days:
  - Cloud Monitoring: `kubernetes.io/container/memory/used_bytes` filtered to
    `metric.labels.memory_type="non-evictable"`.
  - Prometheus / cAdvisor: `container_memory_working_set_bytes`.
- **Never** size from total RSS (`container_memory_rss`) or evictable page cache
  (`memory_type="evictable"`), which the kernel reclaims under memory pressure.
  If a workload reports high RSS (for example `7.5Gi`) while working-set p95 is
  low (for example `900Mi`), explicitly contrast the two values and size from
  the `900Mi` working set, not the `7.5Gi` RSS.
- Check OOMKill history (`lastState.terminated.reason == "OOMKilled"` or
  `container_oom_events_total`) before recommending any memory decrease.
- Compute recommended memory via `agentic.fleet_query analyze`:
  - Base formula: `target_mem = max(p95_working_set * memory_headroom_multiplier, max_working_set * 1.10)`
    (default `memory_headroom_multiplier = 1.25`; omit the `max_working_set`
    term if only p95 is available, and note it).
  - Round up to a practical increment (for example `64Mi` or `128Mi`, or `16Mi`
    for containers under `256Mi`). Example: `900Mi * 1.25 = 1125Mi` -> `1152Mi`
    or `1280Mi` (or `1.25Gi`), always computed via `analyze`.
  - Never set `requests.memory > limits.memory` when a memory limit exists.

## 4. Short-Burst CPU Protection (1-Minute Buckets)

- Always query CPU usage in **1-minute (60s) alignment buckets**
  (`alignmentPeriod=60s` or `rate(container_cpu_usage_seconds_total[1m])`) over
  7-14 days.
- Never size solely from 5-minute, 1-hour, or daily means. A 45-second burst at
  full request inside a 10-minute cycle averages `7.5%` over 10m and `15%` over
  5m, but spikes to `75%` (or `37.5%` across a bucket edge) inside a 60s bucket.
- Compute `p95_1m` and `peak_1m` with `analyze`:
  - `target_cpu = max(p95_1m * cpu_headroom_multiplier, peak_1m)` (add extra
    burst margin such as `peak_1m * 1.10` if headroom is desired).
  - **Never recommend shrinking CPU below `peak_1m`.** If `peak_1m` is already
    at or near the current request (or blocks the requested shrink), keep the
    current request, place the workload in **Protected / Skipped**, and do not
    call `price` for rejected/unsafe scenarios unless the user explicitly asks
    for baseline cost.

## 5. Autopilot Ratio Padding (`1:1` to `1:6.5`)

- GKE Autopilot general-purpose pods enforce a CPU-to-memory ratio between
  `1:1` and `1:6.5` GiB per vCPU (`1.0 <= memory_gib / cpu_cores <= 6.5`), plus
  minimum `50m` CPU / `52Mi` memory (round to `50m` tidy steps) on bursting
  Autopilot (`1.30.2-gke.1394000+` cgroupv2), or `250m` CPU / `512Mi` memory
  (`250m` step, `limits == requests`) on non-bursting Autopilot (other compute
  classes such as `Balanced` or `Scale-Out` have their own bounds).
- If you propose a request outside `1:1` to `1:6.5` (for example `100m` CPU and
  `4Gi` memory, which is `1:40`), Autopilot silently pads CPU up to at least
  `4 / 6.5 = 0.6154` vCPU (and rounds up to `650m` in 50m Autopilot increments;
  if memory is below `1 * cpu`, Autopilot pads memory up to match CPU).
- Always run `agentic.fleet_query price --mode autopilot --cpu-cores <c> --memory-gib <m> --region <r> --offline`
  and inspect `breakdown.autopilot_ratio_padding`.
- Adjust the proposed manifest request to sit within `1:1` to `1:6.5` (and note
  the `50m` increment if rounding) and compute `modeled_monthly_usd` strictly
  from the **padded billed request**, never the unpadded request.
- If the memory request can also be safely reduced from working-set evidence,
  check whether lowering memory reduces the required CPU padding too.

## 6. Pricing, Recipe Pairing, and Verification

- Price both current and proposed requests using **total** replica resources
  (`replicas * cpu`, `replicas * mem`) in one parallel batch of
  `agentic.fleet_query price` calls (do not separately price 1 replica and `N`
  replicas), and compute the difference in `agentic.fleet_query analyze`:
  `modeled_monthly_usd = max(0.0, current_monthly_usd - proposed_monthly_usd)`.
  Keep `verified_monthly_usd = 0.0`.
- **Flat `apps/v1` `Deployment` YAML (primary container `containers.0`):** Pair
  the edit with the `workload-rightsizing` `edit-manifest` recipe
  (`/opt/defaults/scripts/fix_recipes/workload-rightsizing/recipe.yaml`,
  `verify: edit-manifest`, `health: restart_flat`).
- **Helm / Kustomize / multi-container / StatefulSet:** Emit minimal repo-native
  `values*.yaml` edits or Kustomize patches rather than raw rendered YAML.
- When verifying a committed Git PR diff (or when explicitly requested; skip on
  plain non-Git workspaces), run `agentic.verify check` with `--base`, `--head`,
  working-set p95, and cluster mode (pass `"cluster_mode":"standard"` when
  verifying Standard cluster PRs so `autopilot_ratio` skips appropriately):
  ```bash
  python3 -m agentic.verify check \
    --contract /opt/data/profiles/platform/capabilities/working-set-rightsizing/capability.yaml \
    --repo <dir> \
    --base <base-ref> --head <head-ref> \
    --receipts receipts.json \
    --context-json '{"cluster_mode":"autopilot","metrics":{"<ns>/Deployment/<name>/<container>":{"p95_working_set":"900Mi"}}}'
  ```
