# Burst-Aware GPU and TPU Efficiency Reference

Use this procedure with `economics-advisor` to evaluate GPU node pools and TPU
slices over a 14-day window without falsely flagging spiky batch, training,
evaluation, or periodic inference pools as idle.

For a current inventory question, first check the pool machine type, accelerator
configuration and TPU topology. Autoscaling limits do not show provisioned
hardware. Keep separate fact rows for pool definitions, VM instances and
reservations (resource identity, scope, observation time, fields and coverage).
Only a complete inventory of the requested type supports a total or a zero.
A reservation does not show running nodes, and a filtered node list is not a
project VM census. If no configured pools qualify, stop there for current
candidates. Scaled-down or deleted pools may still have past bursts or charges;
those require historical metrics or billing data.

## 1. Telemetry Signals

- **GPU metrics** (Cloud Monitoring / DCGM / GMP):
  - `kubernetes.io/container/accelerator/duty_cycle` (0-100%)
  - `kubernetes.io/container/accelerator/memory_used` and `memory_total`
  - `DCGM_FI_DEV_GPU_UTIL`, `DCGM_FI_DEV_FB_USED`, `DCGM_FI_DEV_MEM_COPY_UTIL`
- **TPU metrics**:
  - `kubernetes.io/container/accelerator/tensorcore_utilization`
  - `kubernetes.io/container/accelerator/duty_cycle`
  - `kubernetes.io/container/accelerator/memory_bandwidth_utilization`
  - `kubernetes.io/container/accelerator/hbm_memory_used`
- **Important:** GPU/TPU memory can remain high even when compute is idle (loaded
  model weights for low-QPS inference), and compute can spike in short windows
  while the 14-day mean looks tiny. Always inspect **distribution** (mean, p50,
  p95, max), **active hours/fraction**, **contiguous burst windows**, and
  **memory footprint**.
- Treat missing DCGM/accelerator metrics as `unknown`, never `0%`.
- Check `.kube-agents/intent.yaml` for DR standby, reserved launch capacity, or
  explicit training schedules before flagging.

## 2. 14-Day Burst-Aware Analysis (`agentic.fleet_query analyze`)

Compute per pool or slice:

- `mean_pct`, `p50_pct`, `p95_pct`, `max_pct`
- `active_buckets` / `active_hours` (buckets `>= active_threshold_pct`, default `20%`)
- `active_fraction_pct = (active_hours / total_hours) * 100`
- `burst_count` (distinct contiguous windows reaching `>= burst_peak_threshold_pct`,
  default `50%`) and `burst_duration_hours`

### Classification Rules

| Class                           | Condition (14-day window)                                                                                                                    | Flag as Idle?           | Default Action                                                                                                                                                                                                                                                                                                 |
| ------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Spiky / Bursty**              | `max_pct >= burst_peak_threshold_pct` (50%) with recurring active burst windows (even if `mean_pct` is 5-15%, e.g., 95% for 6h every 3 days) | **NO - Keep**           | Do NOT flag as idle or recommend deleting/shrinking. Place in **Protected / Skipped**. Optionally note non-destructive queue/provisioning ideas (such as DWS Flex Start or scale-to-zero) _only_ if the workload tolerates scheduling latency, and only as a separate optional note, never as an idle finding. |
| **Chronically Idle / Stranded** | `max_pct < idle_max_util_pct` (10%) AND `p95_pct < idle_p95_util_pct` (5%) across the full 14 days (e.g., ~1.2% flat)                        | **YES - Flag**          | Recommend scale-to-zero (`min-nodes=0`), Dynamic Workload Scheduler (DWS) Flex Start, or consolidation via MIG / time-sharing (see Section 3). Quantify `modeled_monthly_usd`.                                                                                                                                 |
| **Chronically Underutilized**   | `max_pct < burst_peak_threshold_pct` (50%) AND `p95_pct < underutilized_p95_pct` (40%), above the idle floor                                 | **YES - Underutilized** | Recommend consolidation or sharing (MIG or time-sharing) or a smaller accelerator SKU. Quantify `modeled_monthly_usd`.                                                                                                                                                                                         |
| **Active / Healthy**            | Sustained or high p95 utilization (`p95_pct >= 40%`)                                                                                         | **NO**                  | No downsizing action.                                                                                                                                                                                                                                                                                          |

Note: If a pool spikes to `95%` for 6 hours every 3 days, over 14 days (336 hours)
its mean is roughly `~7-9%` (compute exact value with `analyze` from the actual
series/schedule). Because `max_pct` is `95%` across recurring 6-hour bursts, it
is **Spiky / Bursty (KEEP)**, never idle.

## 3. Matching the Recommendation to Hardware and Workload

- **MIG (Multi-Instance GPU):**
  - Hardware-isolated GPU partitions (dedicated memory, cache, and fault
    isolation).
  - Supported on Ampere/Hopper/Blackwell data-center GPUs (`A100`, `H100`,
    `H200`, `B200`); **not** supported on `T4` or `L4`.
  - Best for multi-tenant or latency-sensitive inference needing strict
    isolation at a fraction of a GPU.
- **GPU time-sharing:**
  - Software-based sharing where multiple containers interleave on one GPU
    without strict memory or fault isolation.
  - Works across GPU families including `L4` and `T4` (as well as `A100`/`H100`).
  - Best for dev/test, notebooks, and light internal inference; warn about noisy
    neighbors and VRAM OOM if oversubscribed.
- **Dynamic Workload Scheduler (DWS) Flex Start:**
  - Provisioning mode for queued batch, training, fine-tuning, and evaluation
    jobs (runs up to 7 days) that can tolerate wait time, delivering discounted
    rates without holding 24/7 idle nodes.
  - Pairs cleanly with Kueue and Autopilot or Standard node pools.
- **Scale-to-zero:**
  - Standard node pools: `--enable-autoscaling --min-nodes=0` (or Terraform
    `autoscaling { min_node_count = 0 }`) when workloads can tolerate node boot
    plus driver/image pull cold start.
  - Autopilot: pay per GPU pod request only while pods run.
  - Inference: combine with KEDA or Autopilot when cold-start latency is within
    SLO (if SLO requires instant warm response, note VRAM-loaded standby cost
    and confirm against `intent.yaml`).
- **TPU slices:**
  - Check topology (`single-host` vs `multi-host`, e.g., `2x4`, `4x4`) before
    suggesting changes. Never advise partially resizing a multi-host slice
    without checking JobSet, Kueue, and XLA topology constraints.
  - Evaluate queued resources, Spot, DWS Flex Start, or scale-to-zero between
    training runs.

## 4. Estimating `$/mo` (`modeled_monthly_usd`)

- Compute hourly and monthly estimates with `agentic.fleet_query analyze` using
  supplied or Cloud Billing Catalog rates (`hourly_rate_usd * count * 730`), or
  billed spend from `billing_export_queries.py` when enabled.
- Remember to include both the **accelerator GPU/TPU cost** and the **host VM
  (CPU + RAM) cost** when rates are separated, and clearly state which
  components are included.
- If a pool has an active GPU CUD or reservation, note that deleting nodes alone
  does not reduce the commitment bill unless capacity is reassigned.
- Label every savings estimate `modeled_monthly_usd` (never `verified_monthly_usd`)
  and include a public list-price disclaimer when using list rates.
