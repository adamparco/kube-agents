# Storage and CSI Guard Reference

Use this reference with `conformance-auditor` to inspect storage state and CSI compatibility across clusters or workspace fixtures.

## 1. First-Pass Collection

On a live cluster, run the existing single-pass storage auditor first:

```bash
python3 /opt/data/scripts/audit_storage.py
```

Pass `--kubeconfig <path>` when targeting a non-default kubeconfig. `audit_storage.py` checks PVCs, PVs, StorageClasses, VolumeAttachments, and projected Pod PVC claims in one pass. When it prints `CLEAN_AUDIT_STOP: YES`, do not loop over individual PVCs with `kubectl describe` unless following up on metrics or `fsGroup` checks below (note: `audit_storage.py` does not query kubelet byte utilization or pod `fsGroupChangePolicy`).

Follow up with targeted `agentic.fleet_query k8s` projections (paginated) for:

- `persistentvolumeclaims` (`spec.resources.requests.storage`, `status.capacity.storage`, `status.phase`, `status.conditions`, `spec.storageClassName`, `spec.accessModes`, `metadata.annotations`)
- `storageclasses` (`provisioner`, `volumeBindingMode`, `allowVolumeExpansion`, `reclaimPolicy`, `parameters`, `allowedTopologies`)
- `volumeattachments` (`spec.attacher`, `spec.nodeName`, `spec.source.persistentVolumeName`, `status.attached`, `status.attachError`, `status.detachError`, `metadata.creationTimestamp`, `metadata.deletionTimestamp`)
- `statefulsets` (`spec.volumeClaimTemplates`, `spec.replicas`, `spec.persistentVolumeClaimRetentionPolicy`)
- `pods` / `deployments` (`spec.securityContext`, `spec.volumes`, `metadata.annotations["gke-gcsfuse/volumes"]`, `spec.nodeSelector`, `spec.affinity`)

## 2. Checks and Remediation

### A. PVC Capacity Saturation (>85% warn, >95% critical)

- Compute `used / capacity * 100` with `agentic.fleet_query analyze` (using `parse_k8s_qty` or raw bytes from `kubelet_volume_stats_used_bytes` / `kubelet_volume_stats_capacity_bytes` or workspace metrics).
- `>= pvc_usage_crit_pct` (default `95%`): `critical`. `>= pvc_usage_warn_pct` (default `85%`): `warning`.
- Check the PVC's `StorageClass`:
  - `allowVolumeExpansion: true`: propose a repo-native PR increasing `spec.resources.requests.storage` (and matching `StatefulSet.spec.volumeClaimTemplates` if owned by a StatefulSet). Note `FileSystemResizePending` if a pod restart is required for offline filesystem expansion.
  - `allowVolumeExpansion` false or omitted: flag that online expansion is disabled; propose creating/migrating to an expandable StorageClass or enabling `allowVolumeExpansion: true` (verify CSI driver support first).
- Flag Filestore Basic minimum sizing (1 TiB HDD, 2.5 TiB SSD) and Hyperdisk/PD shrink impossibility (volumes can only expand, never shrink).

### B. Slow Recursive `fsGroup` Mounts (`OnRootMismatch`)

- Flag any Pod, Deployment, or StatefulSet that sets `spec.securityContext.fsGroup` (or `spec.template.spec.securityContext.fsGroup`) while leaving `fsGroupChangePolicy` omitted (defaults to `Always`) or explicitly set to `Always`.
- Raise severity to `warning` (or `critical` if paired with slow-startup/mount-timeout events) especially on `ReadWriteMany` Filestore (`filestore.csi.storage.gke.io`) or large Persistent Disk volumes, where `Always` recursively runs `chown`/`chmod` on every file on every container restart.
- **Remediation**:
  - Set `fsGroupChangePolicy: OnRootMismatch` under `securityContext`.
  - Reuse the declarative `fsgroup-on-root-mismatch` `edit-manifest` recipe (`scripts/fix_recipes/fsgroup-on-root-mismatch/recipe.yaml`) when updating flat `apps/v1` `Deployment` YAML whose `fsGroupChangePolicy` is explicitly `Always` (changing `Always` -> `OnRootMismatch`) or `fsGroup` is `0` (changing to a non-root GID `1..65534`).
  - Note the recipe boundary: if `fsGroupChangePolicy` is omitted, or the workload is a `StatefulSet`, `DaemonSet`, Helm chart, or Kustomize overlay, draft a standard repo-native PR instead (do not force the `edit-manifest` recipe outside its allowed schema).
  - Warn that `OnRootMismatch` only checks the volume root directory's ownership/permissions; if nested files currently have mismatched owners, verify ownership before switching.

### C. `WaitForFirstConsumer` Zone Mismatch

- Distinguish healthy waiting from real mismatch:
  - A `Pending` PVC using a `WaitForFirstConsumer` StorageClass with **no** consumer pod scheduled yet (and no `volume.kubernetes.io/selected-node` annotation) is waiting by design; do not flag it as broken unless explicitly orphaned/stale.
  - Flag a **zone mismatch** when a pod fails scheduling (`FailedScheduling` / `VolumeNodeAffinityConflict`) because the bound PV's `spec.nodeAffinity` (or `volume.kubernetes.io/selected-node` node's `topology.kubernetes.io/zone`) does not match the pod's `nodeSelector`, required `nodeAffinity`, node pool `nodeLocations`, or `StorageClass.allowedTopologies` (or when a pod mounts two zonal PVs pinned to different zones).
- **Remediation**: align the pod's zone/node-pool selector with the PV's zone (if temporary), add the missing zone to the node pool via Terraform/Config Connector, or migrate to a regional StorageClass (`replication-type: regional-pd` or `hyperdisk-balanced-high-availability`) via snapshot/backup restore into the target topology. Never delete the PV to unblock scheduling.

### D. `StatefulSet` `volumeClaimTemplates` Resize Drift

- For every `StatefulSet`, compare each `spec.volumeClaimTemplates[].spec.resources.requests.storage` against the matching live PVCs (`<template-name>-<statefulset-name>-<ordinal>`).
- Flag **resize drift** when live PVC requests (or capacities) differ from `volumeClaimTemplates` (for example, an operator manually patched `data-db-0` and `data-db-1` from `50Gi` to `100Gi` while the `StatefulSet` manifest still requests `50Gi`). Explain the impact: new scale-out replicas (`data-db-2`) or recreated claims inherit the smaller `50Gi` size and fill immediately.
- **Remediation**:
  - Update `spec.volumeClaimTemplates[].spec.resources.requests.storage` in the GitOps repo to match the larger size (and confirm all existing ordinals are expanded to at least that size).
  - Always state the Kubernetes immutability caveat concisely: if the cluster rejects in-place edits to `StatefulSet.spec.volumeClaimTemplates`, the operator runs `kubectl delete statefulset <name> -n <ns> --cascade=orphan` (leaving pods and PVCs running and intact) followed by GitOps reconcile. Never run the delete yourself, and never omit `--cascade=orphan`.

### E. Stuck `VolumeAttachment`

- Flag any `VolumeAttachment` with `status.attached: false` (or `metadata.deletionTimestamp` set) older than `attachment_stuck_minutes` (default `2`), or carrying `status.attachError` / `status.detachError`.
- Note `Multi-Attach error for volume` on `ReadWriteOnce` disks when the old node is `NotReady` or a previous pod is stuck `Terminating` (especially `Deployment` with `strategy.type: RollingUpdate` mounting an RWO PVC; recommend `Recreate` strategy for RWO Deployments).
- Never propose force-deleting a terminating pod or removing a `VolumeAttachment` finalizer until confirming the old VM/node has actually detached the disk (otherwise risk filesystem corruption).

### F. Hyperdisk and GCS FUSE Mismatch

- **Hyperdisk**: verify `provisioner: pd.csi.storage.gke.io` (not legacy `kubernetes.io/gce-pd`), verify the target node pool's machine series supports the requested disk type (`hyperdisk-balanced`, `hyperdisk-balanced-high-availability`, `hyperdisk-extreme`, `hyperdisk-throughput`, `hyperdisk-ml`), verify `accessModes` matches the disk type (for example `ReadWriteMany` is not supported on `hyperdisk-balanced`; use Filestore, `hyperdisk-ml` where supported, or `ReadWriteOnce`), and check `provisioned-iops-on-create` / `provisioned-throughput-on-create` errors in PVC events.
- **GCS FUSE**: verify the cluster has `addonsConfig.gcsFuseCsiDriverConfig.enabled: true`, the pod template carries `metadata.annotations["gke-gcsfuse/volumes"]: "true"`, the CSI volume specifies `driver: gcsfuse.csi.storage.gke.io`, and the workload's Kubernetes ServiceAccount uses Workload Identity Federation with bucket IAM. Note that GCS FUSE does not behave like POSIX block/NFS storage for recursive `fsGroup` or random database writes; pass `uid`/`gid` via `mountOptions` when non-root ownership is needed, and flag stateful databases mounted on GCS FUSE.
