---
name: gke-storage
description: Guidance on managing storage in Google Kubernetes Engine (GKE) clusters.
---

# GKE Storage Best Practices

This skill provides guidance on managing storage in Google Kubernetes Engine (GKE) clusters.

## Overview

GKE supports various storage options, from Persistent Disks to Cloud Storage. Choosing the right storage type and configuring it correctly is essential for performance and reliability.

## Workflows

### 1. Configure Storage Classes

StorageClasses allow you to describe the "classes" of storage you offer. Different classes might map to quality-of-service levels, or to backup policies.

**Example StorageClass Manifest:**

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: premium-rwo
provisioner: pd.csi.storage.gke.io
parameters:
  type: pd-ssd
  replication-type: regional-pd
volumeBindingMode: WaitForFirstConsumer
allowVolumeExpansion: true
```

Setting `allowVolumeExpansion: true` is highly recommended for production.

### 2. Use CSI Drivers

GKE includes container storage interface (CSI) drivers for dynamic provisioning of storage.

- **Compute Engine Persistent Disk CSI Driver**: Default for block storage.
- **Google Cloud Filestore CSI Driver**: For managed NFS (ReadWriteMany).
- **Cloud Storage FUSE CSI Driver**: For mounting GCS buckets as volumes.

**Example using Filestore CSI Driver:**

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: filestore-pvc
spec:
  accessModes:
    - ReadWriteMany
  storageClassName: standard-rwm # Pre-defined for Filestore
  resources:
    requests:
      storage: 1Ti
```

### 3. Compare StatefulSet storage before considering growth

- For each actual Pod claim, compare the matching `volumeClaimTemplates` request, PVC `spec.resources.requests.storage`, PVC `status.capacity.storage` and bound PV capacity. Report the phase, resize conditions and `status.allocatedResourceStatuses.storage`. If the request exceeds capacity or resize is in progress or failed, investigate the existing operation; do not ask for another increase. Say when no pending resize is observed. Capacity is not utilization.
- Templates size new claims; changing one does not resize existing PVCs. A smaller existing claim may be intentional. A larger one does not justify shrinking it or changing the template without checking what new replicas need. Never suggest deleting a claim or StatefulSet to align sizes.
- Keep a comparison read-only. Confirm the intended size with the owner and verify a restorable backup first. Only if growth is needed, not pending, and the StorageClass permits expansion (`allowVolumeExpansion: true`), review in-place growth with the owner after checking CSI and filesystem support. Do not assume it will complete online.

## Best Practices

1. **Use CSI Drivers**: Always use the official Google Cloud CSI drivers for best integration and performance.
2. **Enable Volume Expansion**: Always set `allowVolumeExpansion: true` in your StorageClasses to allow for growth.
3. **Choose the Right Disk Type**: Use `pd-ssd` or `pd-extreme` for I/O intensive workloads, and `pd-standard` or `pd-balanced` for others.
4. **Use ReadWriteMany Carefully**: Filestore (NFS) is great for sharing data among multiple Pods, but be aware of file locking and consistency semantics.
