# GKE Maintenance Policy Precedence

When answering whether an upgrade can run now, evaluate rules from **highest precedence to lowest precedence** separately for each `(plane, upgrade-type)` pair: control-plane minor, control-plane patch, node minor, and node patch.

Always separate **live observed cluster configuration** (from read-only `gcloud` or `agentic.fleet_query gcp`) from **hypothetical scenarios** supplied by the user.

## 1. Precedence Order (Highest to Lowest)

1. **Manual (user-initiated) upgrades:** Maintenance windows and exclusions do not defer an upgrade requested through the Console or `gcloud container clusters upgrade`. That doesn't guarantee an immediate start. Before claiming eligibility, verify that the target version is offered for this cluster and check for conflicting operations. If unchecked, say so. Evaluate any subsequent automatic node upgrades separately.
2. **Critical security and emergency control-plane repairs:** urgent platform security patches and reliability fixes can override maintenance windows and exclusions when required to protect cluster integrity or availability.
3. **Mandatory End-of-Support (EOS / EOSS) and N-2 version skew overrides:**
   - Exclusions and maintenance windows **cannot** keep a cluster on a minor version past its End of Support. On `RAPID`, `REGULAR`, and `STABLE`, the boundary is **End of Standard Support (EOSS)**. On `EXTENDED`, the boundary is **End of Extended Support** (Extended adds an extra cluster management surcharge; check `agentic.fleet_query price --cpu-cores 0 --memory-gib 0 --release-channel extended --clusters <N>`).
   - Once a cluster reaches or passes EOSS (or End of Extended Support on `EXTENDED`), GKE initiates a **mandatory automatic upgrade** to a supported minor version, overriding exclusions (including `NO_UPGRADES`, `NO_MINOR_UPGRADES`, and `NO_MINOR_OR_NODE_UPGRADES`) and maintenance windows.
   - **N-2 node-pool skew:** GKE enforces the Kubernetes version skew ceiling (nodes may lag the control plane by at most two minor versions, `N-2`). Before a control plane advances to `N+1` while a node pool sits at `N-2`, GKE forces the lagging node pool to upgrade first (even if `autoUpgrade` is disabled or an exclusion is active) to avoid violating supported skew. Always inspect both `currentMasterVersion` and every `nodePools[].version`.
4. **Active maintenance exclusions** (`startTime <= now <= endTime` in UTC): override overlapping recurring maintenance windows for the scopes they block. If multiple exclusions overlap, the **most restrictive** active scope for that `(plane, upgrade-type)` wins.
5. **Maintenance windows** (`recurringWindow` or `dailyMaintenanceWindow`): if no active exclusion blocks that `(plane, upgrade-type)`, automatic upgrades only **start** while the window is open. If **no** maintenance window is configured, automatic upgrades may start at any time.
6. **Release channel and fleet rollout sequencing (lowest):** selects _which_ version is offered and the default rollout cadence (`RAPID`, `REGULAR`, `STABLE`, `EXTENDED`, or unenrolled). Release-channel auto-upgrades always respect active exclusions and maintenance windows unless overridden by rules 1-3. Fleet rollout sequences can further hold a downstream cluster group until an upstream group finishes soaking.

## 2. Maintenance Exclusion Scope Matrix

API and KCC names are uppercase (`NO_UPGRADES`, `NO_MINOR_UPGRADES`, `NO_MINOR_OR_NODE_UPGRADES`); `gcloud` CLI flags accept lowercase equivalents (`no-upgrades`, `no-minor-upgrades`, `no-minor-or-node-upgrades`).

| Scope                       | Control plane minor | Control plane patch | Node minor | Node patch  | Max duration and EOS tracking                                                                                                        |
| --------------------------- | ------------------- | ------------------- | ---------- | ----------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `NO_UPGRADES` (default)     | Blocked             | Blocked             | Blocked    | Blocked     | Max **90 days**; fixed `endTime` only (cannot track EOS; recommended < 30 days). Still subject to critical repairs and EOS override. |
| `NO_MINOR_UPGRADES`         | Blocked             | **Allowed**         | Blocked    | **Allowed** | Up to minor version EOS (fixed `endTime` or dynamic EOS tracking; recommended < 6 months).                                           |
| `NO_MINOR_OR_NODE_UPGRADES` | Blocked             | **Allowed**         | Blocked    | Blocked     | Up to minor version EOS (fixed `endTime` or dynamic EOS tracking; recommended < 6 months).                                           |

**Common trap (`NO_MINOR_UPGRADES`):** if a user asks "will a patch security upgrade still run while `NO_MINOR_UPGRADES` is active?", answer **YES** for both the control plane and nodes (within the recurring maintenance window if configured, or anytime if no window is configured, and subject to node-pool `autoUpgrade`). Only `NO_UPGRADES` blocks control-plane patches; only `NO_UPGRADES` or `NO_MINOR_OR_NODE_UPGRADES` blocks node patches.

Also check node-pool-level maintenance exclusions (`nodePools[].maintenanceExclusions` / `upgradeSettings`) when present, and note that expired exclusions (`endTime < now`) or future exclusions (`startTime > now`) do not block right now.

## 3. Maintenance Window Rules

- Requires at least **48 hours** of cumulative availability in any rolling **32-day** period.
- Only contiguous blocks of at least **4 hours** count toward the 48-hour minimum.
- `RRULE` (for example `FREQ=WEEKLY;BYDAY=SA,SU`), `startTime`, and `endTime` are evaluated in **UTC**, even though Cloud Console displays local time. Watch for day-of-week rollover across time zones.
- If a maintenance window closes while a surge node-pool upgrade is in progress, GKE pauses starting new node upgrades and resumes during the next open window (verify ongoing state in `gcloud container operations list`).

## 4. Two-Step `emulatedVersion` Soak and EOSS Interaction

On supported GKE minor upgrades (GKE 1.33+), control-plane minor upgrades use a two-step rollback-safe sequence:

1. **Step 1 (Binary upgrade / soak):** GKE upgrades control-plane binaries from `N` to `N+1` while keeping `emulatedVersion` (`currentEmulatedVersion` / `rollbackSafeUpgradeStatus`) pinned at `N`. API behavior, feature gates, and storage stay compatible with `N`. **Rolling back to `N` is only possible during this soak step.**
2. **Step 2 (Finalization):** after the soak duration expires (configurable `--control-plane-soak-duration` from 6 hours to 7 days; typical automated default around 24 hours; verify exact limits via `developer_knowledge` or `gke` MCP) or upon manual completion, GKE advances `emulatedVersion` to `N+1`. Once finalized, **minor-version rollback to `N` is no longer possible**.

**Interactions with maintenance policy and EOSS:**

- During normal operation, Step 2 finalization respects active maintenance windows and exclusions that cover the control-plane minor upgrade.
- **EOSS override trap:** staying in an `emulatedVersion` soak at `N` does **not** extend `N`'s End of Standard Support date. When `N` hits EOSS (or the maximum soak/mandatory deadline expires), GKE can **force finalization** of `emulatedVersion` to `N+1` even during a maintenance exclusion or outside a maintenance window, immediately **closing the rollback window** and exposing `N+1` API removals/changes.
- **Skew impact:** while `emulatedVersion` remains at `N`, node pools cannot rely on `N+1` APIs; once Step 2 promotes `emulatedVersion` to `N+1`, the `N-2` skew boundary moves forward (so pools at `N-2` relative to `N+1` become eligible for mandatory upgrade before the next minor jump).
- **Mitigation before EOSS:** do not rely on an exclusion or `emulatedVersion` soak to defer past EOSS. Either validate deprecated APIs and complete the Step 2 soak before EOSS (while keeping time to roll back), or evaluate enrolling in `EXTENDED` before standard support ends.

## 5. Interpreting the `PAUSED` Badge

Never assume a `PAUSED` badge means all upgrades are permanently blocked or that the cluster is unhealthy. Inspect live fields to distinguish:

1. **Active maintenance exclusion:** check `maintenancePolicy.window.maintenanceExclusions` and its exact scope (`NO_MINOR_UPGRADES` still permits patches).
2. **Maintenance window closed mid-rollout:** surge upgrade or step progression stopped starting new work until the next open UTC window.
3. **Two-step `emulatedVersion` soak:** control-plane binary is at `N+1` while `emulatedVersion` stays at `N` waiting for the soak timer, manual completion, or next allowed window.
4. **Fleet rollout sequence hold:** upstream cluster group is still `SOAKING`, `RUNNING`, or `PAUSED`.
5. **GKE platform-side pause:** GKE paused an automatic version rollout due to a detected regression or release hold.
6. **Blocking `PodDisruptionBudget`:** a node drain is held waiting for eviction allowance (GKE holds up to 1 hour per node before forcing eviction).

## 6. Read-Only Live Inspection Commands

```bash
# List clusters with version, release channel, and maintenance policy
gcloud container clusters list --project <project> \
  --format="json(name,location,currentMasterVersion,releaseChannel,maintenancePolicy)"

# Inspect one cluster including emulated version, rollback-safe status, and node pools
# (Project plain `nodePools` with `json(...)`; gcloud silently drops `nodePools[].*` in json projections.)
gcloud container clusters describe <cluster> --location <location> --project <project> \
  --format="json(name,location,currentMasterVersion,currentEmulatedVersion,emulatedVersion,rollbackSafeUpgradeStatus,releaseChannel,maintenancePolicy,statusMessage,conditions,nodePools)"

# Check recent upgrade or maintenance operations
gcloud container operations list --project <project> \
  --filter="targetLink~<cluster>" --limit=10

# Check channel defaults and valid versions for the location
gcloud container get-server-config --location <location> --project <project>
```

When comparing cluster configs across a project, explicitly flag any cluster with **no** `maintenancePolicy.window` (upgrades may run anytime) and compare the live UTC timestamp against every exclusion's `startTime` and `endTime`. Note any clusters enrolled in `RAPID` vs `REGULAR` vs `STABLE` vs `EXTENDED`.
