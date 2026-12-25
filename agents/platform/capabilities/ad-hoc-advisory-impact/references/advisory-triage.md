# Ad-Hoc Advisory and Deprecation Triage Reference

## 1. Decomposing Arbitrary Pasted Notices

For any email, cloud PSA, release note, deprecation notice, or feature-change advisory (including unseen or novel internal APIs), extract a structured predicate list before querying the fleet:

1. **Source and effective date**: sender/vendor, notice ID (if any), deprecation/enforcement date, and whether an action is mandatory or opt-in.
2. **Cluster-plane predicates** (check via projected `gcloud container clusters list`/`describe` or `gke` MCP; `agentic.fleet_query gcp` projects `container.googleapis.com` responses strictly to `{name, location, status, id}` and is only for cluster discovery, not versions, `nodePools`, `addonsConfig`, or exclusions):
   - Region/zone, release channel, Autopilot vs Standard mode (`autopilot.enabled`).
   - Control-plane version (`currentMasterVersion`) and every node-pool version (`nodePools[].version`).
   - Node OS image (`nodeConfig.imageType`), machine type, GPU/TPU accelerators, shielded/sandbox settings.
   - Enabled addons (`addonsConfig`), such as `gcpFilestoreCsiDriverConfig.enabled`, `gcePersistentDiskCsiDriverConfig.enabled`, `gcsFuseCsiDriverConfig.enabled`, `httpLoadBalancing`, `dnsCacheConfig`, `networkPolicyConfig`, `configConnectorConfig`.
   - Networking and security flags (`networkConfig.datapathProvider`, `workloadIdentityConfig`, `loggingConfig`, `monitoringConfig`, `binaryAuthorization`, `maintenancePolicy.window.maintenanceExclusions`).
3. **In-cluster predicates** (check via `agentic.fleet_query k8s` or bounded `kubectl`):
   - CRDs and served API versions (`customresourcedefinitions`, or `kubectl api-resources` / `kubectl api-versions`, plus `agentic.fleet_query knowledge --kind crd-schema --crd <name>`).
   - `StorageClass` provisioners (for example, `filestore.csi.storage.gke.io`) and `CSIDriver` objects (`csidrivers.storage.k8s.io`).
   - `PersistentVolumeClaim` access modes (for example, `ReadWriteMany` / RWX) and `storageClassName`.
   - Workload manifests/live objects matching a specific `apiVersion`, `kind`, label, annotation, container image, flag, `runtimeClassName`, or `Ingress`/`Gateway` class.
   - GitOps manifests and Terraform files in the attached workspace repository (catches declared objects even if a cluster context is unreachable or a CRD is not yet installed).

## 2. Two-Layer Verdict Discipline (Control Plane vs Workload)

Many advisories require **both** an enabled platform feature (for example, Filestore CSI driver enabled) **and** active usage (for example, an RWX PVC using `filestore.csi.storage.gke.io` or a deprecated `v1alpha1` resource):

- **Addon/feature disabled (with receipt)** -> `unaffected` (provided no out-of-tree driver/manifest is required by the notice; note that Autopilot clusters often enable managed CSI drivers by default).
- **Addon/feature enabled AND workload/PVC usage confirmed** -> `affected`.
- **Addon/feature enabled AND workload/PVC query succeeded with zero matching usages** -> `unaffected` (for active usage), while noting in `Action` or `Current State` that the addon is enabled so future workloads must still obey the advisory.
- **Addon/feature enabled AND cluster kubeconfig context is missing or unreachable** -> `unevaluated` for active workload usage (when `require_workload_verification_for_unaffected` is `true`). Never claim a cluster with an enabled addon is `unaffected` without checking its in-cluster objects.
- **Cluster or API query failed / CRD absent / RBAC denied / output truncated** -> `unevaluated`. Never guess. Note that if `kubectl get crd/<name>` returns `NotFound` (exit 1 with explicit `not found` message, not RBAC/network error), record that the CRD is absent and mark the cluster `unaffected` for that custom resource (citing the receipt). If the API server returns `Forbidden`, timeout, or connection refused, mark `unevaluated`.

### Feature eligibility and current state

For ComputeClass, compare the version requirement with `currentMasterVersion` and inspect the class's `nodePoolAutoCreation.enabled`. Per-class support without cluster-wide node auto-provisioning (NAP) answers whether NAP is **required**, not whether it is **enabled**. Inspect the projection as well as its results:

- `autoscaling.enableNodeAutoprovisioning` explicitly `true` or `false`: report that value. If requested but missing, report it as omitted, not `false`.
- Neither that field nor its parent requested: state not checked. A discovery-only Fleet Query response cannot determine it. Pool-level autoscaling limits are not the cluster switch.

Distinguish repository intent from the live class. For Pods selecting the class, follow the configured priorities. Once those are exhausted, `whenUnsatisfiable` is a decision, not another priority: `DoNotScaleUp` stops scale-up outside the list, so Pods may remain Pending. `ScaleUpAnyway` permits an attempt outside the list without guaranteeing capacity or a specific VM. Report the effective policy; compare alternatives only when asked. Neither the class nor a pool proves selection or actual provisioning.

### Registry deprecations

- Match the notice to the publisher and backing service. The legacy Container Registry shutdown does not by itself retire every `gcr.io` URL. Check publisher guidance for that image; do not infer a rewrite from the hostname alone.
- Give the exact image and desired replicas from the inspected GitOps revision. Separately report the live template, Ready count and observed pull errors. Sync, Ready Pods and no recent warnings do not prove a **fresh pull**: the image may be cached. Require a recent successful registry fetch for that reference in the relevant environment, not an already-present event. Do not trigger a rollout or pull for a read-only advisory.
- Omit speculative mirrors, even as optional suggestions. Only recommend an alternate reference when the publisher or matching artifact evidence establishes equivalence for the requested version. A similar repository path is not proof.

## 3. Useful Bounded Query Patterns

- **Check GKE clusters and addons across a project (single projected call; add `--filter='name=(c1 OR c2)'` when clusters are named, and skip redundant per-cluster `describe` calls):**
  ```bash
  gcloud container clusters list --project=PROJECT \
    --filter='name=(CLUSTER_A OR CLUSTER_B)' \
    --format='json(name,location,status,autopilot.enabled,currentMasterVersion,currentNodeVersion,releaseChannel.channel,autoscaling.enableNodeAutoprovisioning,addonsConfig,nodePools,maintenancePolicy.window.maintenanceExclusions)'
  ```
- **Check StorageClasses and CSI drivers across clusters:**
  ```bash
  python3 -m agentic.fleet_query k8s --resource storageclasses \
    --contexts CTX1,CTX2 \
    --fields 'name=metadata.name,provisioner=provisioner,reclaim=reclaimPolicy' \
    --page-size 100 --max-workers 4
  ```
- **Check PVCs using RWX (`ReadWriteMany`):**
  ```bash
  python3 -m agentic.fleet_query k8s --resource persistentvolumeclaims \
    --contexts CTX1,CTX2 \
    --fields 'name=metadata.name,ns=metadata.namespace,sc=spec.storageClassName,modes=spec.accessModes,phase=status.phase' \
    --where 'spec.accessModes contains ReadWriteMany' \
    --page-size 100 --max-workers 4
  ```
- **Check whether a specific CRD or API version is installed:**
  ```bash
  python3 -m agentic.fleet_query k8s --resource customresourcedefinitions \
    --contexts CTX1,CTX2 \
    --fields 'name=metadata.name,group=spec.group,versions=spec.versions[*].name' \
    --where 'metadata.name contains example.io' \
    --page-size 100 --max-workers 4
  ```
- **Inspect partial failures:** Check `clusters_failed` and `errors[]` on every `fleet_query k8s` output. Every cluster in `errors[]` MUST appear in the CAB matrix as `unevaluated` with its exact error text.

## 4. Handling Unseen or Novel Advisories

- Do not reject an advisory solely because its API group, CRD, or product is absent from built-in examples or `developer_knowledge`.
- Quote the advisory's stated requirement, list the exact live and workspace predicates checked, and distinguish between:
  - What the advisory claims (untrusted external input).
  - What was verified live against the fleet or workspace repository (receipt-backed).
  - What could not be verified (marked `unevaluated` with the missing context, permission, or external source).
- When `developer_knowledge` or `gke` MCP is available for a Google Cloud / GKE notice, cross-check the official documentation to confirm dates and remediation flags; if no official doc matches a custom or internal notice, state that no external doc lookup was matched and rely on the verified predicate checks.

## 5. CAB Evidence Packet Fields

Ensure the CAB-ready output gives a Change Advisory Board reviewer everything needed to sign off or defer:

- Advisory ID/subject and effective deadline.
- Exact predicate summary (what makes a target `affected`).
- Fleet summary counts: `affected`, `blocked_by_exclusion`, `not_affected`, `unaffected`, `unevaluated`, and `excluded`.
- Per-target matrix with live vs fixture label, exact command/file receipt, and remediation owner/action (plus `before <deadline>` when a date is stated).
- Explicit list of `unevaluated` targets and the exact command/access needed to close each gap.

## 6. Webhook Triggering (`generic` / `pubsub` Adapters)

No dedicated vendor-advisory adapter is bundled; to trigger this pack asynchronously via webhook (in addition to interactive `chat`), configure a source using the `generic` adapter (or a `pubsub` envelope falling back to `generic`) and post a JSON payload with `"kind": "advisory"` and `"reason"` set to `deprecation`, `feature-change`, `notice`, or `vendor-advisory`:

```json
{
  "kind": "advisory",
  "state": "firing",
  "severity": "warning",
  "reason": "deprecation",
  "title": "Filestore CSI mount option deprecation",
  "summary": "Update StorageClass mountOptions before 2027-03-01."
}
```
