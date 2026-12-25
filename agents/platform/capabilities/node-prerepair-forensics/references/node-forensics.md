# Node Pre-Repair Forensics and Preservation Commands

Use this guide with `node-prerepair-forensics` when triaging `NodeNotReady`, `KernelDeadlock`, `FailedToDrainNode`, or `NodeHasDiskPressure` events before GKE node auto-repair deletes and recreates the VM (typically after ~10-30 minutes of consecutive unhealthy status).

## 1. Read the Frozen `node-failure` Snapshot First

Inspect `kube-agents.snapshot/v1` (`spec_name: node-failure`) **before** querying live state, because auto-repair may delete the `Node` object and underlying VM mid-investigation.

Record:

- `snapshot_id`, `captured_at`, `node` name, `cluster`, `location`, `zone` (from `topology.kubernetes.io/zone` label), `project`, `nodepool` (from `cloud.google.com/gke-nodepool` label), OS image, kernel version, kubelet/containerd version, and whether the cluster is **Standard** or **Autopilot** (check `cloud.google.com/gke-provisioning` or cluster `autopilot.enabled`).
- Every snapshot item's `status`, `exit_code`, and `stdout_sha256` (`node-object`, `node-describe`, `node-events`, `node-pods`).
- Note `spec.unschedulable` and existing taints (`node.kubernetes.io/not-ready`, `node.kubernetes.io/disk-pressure`, etc.).

For a historical incident, answer what happened in the requested window even when the node is healthy now. For a history or replacement decision alone, do not emit preservation commands unless requested.

If the node is currently healthy (`Ready=True` and all pressure/deadlock conditions `False` with 0 abnormal events), state that clearly (no active fault), skip fetching full live serial-port logs, collapse the diagnostic matrix into a short summary (`Ready=True`, one combined row for normal `False` pressure/deadlock/runtime conditions, plus `events`/`pods` or any `PRESENT`/`UNVERIFIED` signal), and for a preservation request still emit the compact Section 3 copy-paste commands clearly labeled **`NOT EXECUTED - Operator Verification Required`** (as reference commands if the node degrades). Use short SHA-256 prefixes and single-line commands so the entire block (including `get-serial-port-output` and `sosreport`) fits cleanly.

## 2. Diagnostic Signal Matrix

Check every signal below and report `PRESENT`, `ABSENT`, or `UNVERIFIED` with its timestamp and citation (keep the matrix compact by grouping all normal `ABSENT` conditions on one line when the node is healthy):

| Signal                                             | Where to check                                                                        | What to look for                                                                                                                                                                                                                                      |
| :------------------------------------------------- | :------------------------------------------------------------------------------------ | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Node conditions                                    | `node-object` `.status.conditions[]`, `node-describe`                                 | `Ready`, `MemoryPressure`, `DiskPressure`, `PIDPressure`, `NetworkUnavailable`, `KernelDeadlock`, `ReadonlyFilesystem`, `FrequentUnregisterNetDevice`, `FrequentKubeletRestart`, `FrequentDockerRestart`, `FrequentContainerdRestart`, `ContainerGCE` |
| `PLEG` / runtime stall                             | `Ready` condition message, `node-events`, `k8s_node` Cloud Logging                    | `PLEG is not healthy: pleg was last seen active ...`, `ContainerGCE` `True` alongside `PLEG` stall (points to kubelet/containerd saturation rather than total VM freeze), `container runtime status check may not have completed`                     |
| `conntrack` saturation                             | `node-events`, serial port output, `k8s_node` logs                                    | `nf_conntrack: table full, dropping packet`, `conntrack` insert failures                                                                                                                                                                              |
| Disk / inode / log-rotation pressure               | `DiskPressure` condition, `node-events`, `k8s_node` logs, `node-pods`                 | `eviction manager: attempting to reclaim ephemeral-storage` / `imagefs` / `nodefs`, `Failed to rotate log for container`, `no space left on device`, small `pd-standard` boot disk throttling under heavy container logging                           |
| PID pressure                                       | `PIDPressure` condition, `node-events`                                                | `PIDPressure=True`, `pid.available` below threshold, `fork: retry: Resource temporarily unavailable`                                                                                                                                                  |
| Kernel / OOM / host freeze                         | `KernelDeadlock`, serial port output (`--port=1`)                                     | `task <name> blocked for more than ... seconds`, `BUG: soft lockup`, `kernel panic`, `oom-kill` / `Out of memory: Killed process`, `task gcfsd ... blocked`                                                                                           |
| Drain / PDB blocker                                | `FailedToDrainNode` events, `node-pods`                                               | Remaining non-DaemonSet pods, restrictive `PodDisruptionBudget` (`disruptionsAllowed: 0`), `local-storage` or `safe-to-evict: "false"` pods                                                                                                           |
| Preemption / Spot / host maintenance / auto-repair | Cloud Audit Logs and GKE operations (when `criteria.check_preemption_logs` is `true`) | `compute.instances.preempted`, `compute.instances.migrateOnHostMaintenance`, `compute.instances.terminateOnHostMaintenance`, `compute.instances.hostError`, `compute.instances.repair.recreateInstance`, `REPAIR_NODES` operation                     |

Read-only follow-up commands (run only if not already in the snapshot and live access is permitted):

```bash
# Serial port output (read-only; preserves kernel panic / lockup / conntrack lines)
gcloud compute instances get-serial-port-output <node> \
  --zone=<zone> --project=<project> --port=1

# Recent GKE operations (check for REPAIR_NODES or UPGRADE_NODES)
gcloud container operations list \
  --project=<project> --filter='targetLink~<cluster>' --limit=20 --format=json

# VM System Events when check_preemption_logs is enabled. Use the incident
# VM identity and [start, end) UTC window below, not a relative lookback.
gcloud logging read 'log_id("cloudaudit.googleapis.com/system_event") AND resource.type="gce_instance" AND resource.labels.instance_id="<instance_id>" AND resource.labels.zone="<zone>" AND timestamp>="<start_utc>" AND timestamp<"<end_utc>"' --project=<project> --limit=25 --format='json(timestamp,resource.labels.instance_id,resource.labels.zone,protoPayload.methodName,protoPayload.status.code)'
```

Match the node's `spec.providerID` project, zone and name and its numeric `container.googleapis.com/instance_id` annotation to the VM alive during the incident. A node created after the window began cannot identify an earlier VM. Use RFC3339 timestamps ending in `Z`; for “around” a time, state the assumed hour either side. Check supplied evidence first. Cite the exact timestamp and method for a successful matching event. A host maintenance migration can leave the guest running; termination, restart, preemption and a GKE repair are distinct. Current readiness, pressure and upcoming maintenance inform replacement planning, not historical absence or continuous uptime.

The broker filters `compute.instances.migrateOnHostMaintenance`. No visible matches, missing identity, denied or incomplete reads, and a full page are not evidence of absence. To verify a migration, request an approved incident System Event extract covering that method, project, zone, VM ID and UTC window. Do not change access or try another route. If any read-only command is refused or times out, stop retrying and include it in **Evidence Gaps & Next Checks**.

## 3. Copy-Paste Preservation and Capture Commands (DO NOT EXECUTE)

**NEVER execute any command in this section.** Always substitute the real `<node>`, `<pool>`, `<cluster>`, `<location>`, `<zone>`, and `<project>` from the snapshot (leave `<...>` only when unavailable and note it clearly). Always print a prominent heading: **`NOT EXECUTED - Operator Verification Required`**.

Check cluster mode first:

- **Standard clusters**: operator may cordon, annotate for Cluster Autoscaler, snapshot the boot disk, pause auto-repair at the **node-pool** level, and collect a `sosreport` over SSH.
- **Autopilot clusters**: GKE manages node health automatically. Node auto-repair **cannot** be disabled, and SSH / `sosreport` are not supported. Rely on the frozen snapshot, Cloud Logging, and `get-serial-port-output` (if permitted), or open a Cloud Support case.

When outputting Section 3, emit **one compact fenced `bash` block** with single-line commands (substituting real identifiers) directly under **`NOT EXECUTED - Operator Verification Required`**, preceded by the two short 1-line verification warnings (no built-in per-node auto-repair annotation; no `gcloud alpha container export-sosreport`).

### A. Block Cluster Autoscaler Scale-Down (Does NOT Pause Auto-Repair)

Use the **node** annotation `cluster-autoscaler.kubernetes.io/scale-down-disabled="true"` to keep Cluster Autoscaler from removing an idle or cordoned node. (Do **not** confuse it with `cluster-autoscaler.kubernetes.io/safe-to-evict`, which is a **Pod** annotation controlling pod eviction, not a Node annotation.)

```bash
# Prevent Cluster Autoscaler from scaling down this node (does NOT stop GKE auto-repair)
kubectl annotate node <node> cluster-autoscaler.kubernetes.io/scale-down-disabled="true"

# Optional, only if a specific pod must not be evicted by Cluster Autoscaler (Pod annotation, not Node)
kubectl annotate pod <pod> -n <ns> cluster-autoscaler.kubernetes.io/safe-to-evict="false"
```

### B. Cordon and Pause GKE Node Auto-Repair (Verify Against Current Docs)

> **Verify against GKE documentation before running:** GKE does **not** document a built-in per-node Kubernetes annotation or label (such as `cloud.google.com/gke-prevent-node-autorepair` or `node.kubernetes.io/prevent-node-autorepair`) to stop auto-repair on an individual node. Do **not** rely on an unverified per-node annotation to save a VM; confirm against `https://cloud.google.com/kubernetes-engine/docs/how-to/node-auto-repair` (unless your cluster runs a custom internal controller that honors one).

On **Standard** clusters, the documented control is at the **node-pool** level (note: this disables auto-repair for **every** node in `<pool>`, and re-enable immediately after evidence collection; also check whether GitOps/Terraform manages `management.auto_repair` or whether a release-channel/org policy blocks disabling it):

```bash
# 1. Stop new pods from scheduling onto the node (does NOT pause auto-repair)
kubectl cordon <node>

# 2. Standard only: temporarily pause auto-repair on the entire node pool (verify against GKE docs)
gcloud container node-pools update <pool> \
  --cluster=<cluster> \
  --location=<location> \
  --project=<project> \
  --no-enable-autorepair

# 3. Optional: capture a point-in-time boot-disk snapshot before auto-repair deletes the VM
gcloud compute disks snapshot <node> \
  --zone=<zone> \
  --project=<project> \
  --snapshot-names=forensics-<node>-<utc-ts>
```

### C. Collect Diagnostic Bundle (`sosreport` on COS Standard Nodes)

> **Verify against current `gcloud` and COS docs:** Standard `gcloud` releases do **not** ship a `gcloud alpha container export-sosreport` subcommand (verify with `gcloud alpha container --help` before running any preview command). On Container-Optimized OS (COS) Standard nodes, collect serial output and run `sosreport` over SSH, then copy the archive with `gcloud compute scp`. Check free disk space first when `DiskPressure` is active, and inspect/redact the unencrypted archive before sharing externally.

```bash
# Save serial port output locally
gcloud compute instances get-serial-port-output <node> \
  --zone=<zone> --project=<project> --port=1 > <node>-serial.log

# Standard COS node only: generate sosreport (verify flags against COS sosreport docs;
# check `df -h` first if DiskPressure is active)
gcloud compute ssh <node> \
  --zone=<zone> --project=<project> \
  --command='df -h && sudo sosreport --batch'

# Copy the generated archive (replace filename with the path printed by sosreport)
gcloud compute scp \
  <node>:/var/tmp/sosreport-<archive>.tar.xz ./ \
  --zone=<zone> --project=<project>
```

### D. Cleanup / Restore After Capture (DO NOT EXECUTE)

```bash
# Re-enable auto-repair on the Standard node pool once diagnostics are saved
gcloud container node-pools update <pool> \
  --cluster=<cluster> \
  --location=<location> \
  --project=<project> \
  --enable-autorepair

# Remove the temporary scale-down annotation (and uncordon only if the node is healthy)
kubectl annotate node <node> cluster-autoscaler.kubernetes.io/scale-down-disabled-
kubectl uncordon <node>
```
