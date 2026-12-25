# Workload Identity Federation (WIF) 6-Hop 403 Tracer

Use this guide with `wif-iam-403-tracer` when a Pod gets HTTP 403, `PERMISSION_DENIED`, `iam.serviceAccounts.getAccessToken` denied, metadata-server errors, or unexpectedly runs as the node default Compute Engine service account.

## 1. Classify the Error Signature First

| Error signature                                                                                                              | Most likely hop / path                                                                                                                                                                                                 |
| :--------------------------------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `403` `iam.serviceAccounts.getAccessToken` denied                                                                            | Legacy GSA impersonation path: check **Hop 5** (`roles/iam.workloadIdentityUser`), or check **Hop 4** for a stray `iam.gke.io/gcp-service-account` annotation if direct binding was intended.                          |
| `403 PERMISSION_DENIED` on target API (no `getAccessToken`)                                                                  | **Hop 6** (missing target IAM role, Org Policy, IAM Deny, or VPC SC), or **Hop 5** when using direct KSA binding, or **Hop 4** missing annotation causing the KSA principal (not the GSA) to call the target API.      |
| `403` or `200` naming `<number>-compute@developer.gserviceaccount.com` (node GSA)                                            | **Silent node-GSA fallback**: check **Hop 1** (cluster WI pool) and **Hop 2** (node pool `GCE_METADATA` instead of `GKE_METADATA`).                                                                                    |
| `could not find default credentials`, `cannot find the metadata server`, `403`/`404`/timeout on `169.254.169.254` at startup | **`initContainer` metadata-server race**, `gke-metadata-server` crash/OOM on that node, DNS failure on `metadata.google.internal`, or egress `NetworkPolicy` blocking `169.254.169.254:80` / `sts.googleapis.com:443`. |
| `Invalid form of account ID <project>.svc.id.goog`                                                                           | Legacy GSA impersonation missing `iam.gke.io/return-principal-id-as-email: "true"` on the KSA (not a missing IAM role).                                                                                                |

## 2. Exact 6-Hop Verification Chain

Evaluate every hop in order and output a compact 6-row table (`Hop | Resource | Status | Detail | Receipt`). Use strictly `PASS`, `FAIL`, or `UNVERIFIED` (never hybrid labels like `PASS / UNVERIFIED`; mark `UNVERIFIED` when not directly observed). Keep each cell brief with short SHA-256 prefixes. Summarize passing hops in one line under Ruled-Out Causes rather than repeating every row as a separate paragraph. When the evidence states all 6 hops are configured without per-hop details, still print the compact 6-row table and focus on the edge cases below (omit the timeline if only a few timestamps exist; put timestamps inline).

| Hop       | Check                                                                        | Read-only command                                                                                                                                                                                                                                                | Pass condition                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| :-------- | :--------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Hop 1** | Cluster Workload Identity pool                                               | `gcloud container clusters describe <cluster> --location=<location> --project=<project> --format='value(workloadIdentityConfig.workloadPool)'`                                                                                                                   | Non-empty, equals `<PROJECT_ID>.svc.id.goog` (or Fleet host `<HOST_PROJECT_ID>.svc.id.goog`).                                                                                                                                                                                                                                                                                                                                                                              |
| **Hop 2** | Node pool metadata mode (on the Pod's actual node)                           | `kubectl get node <node> -o jsonpath='{.metadata.labels.cloud\.google\.com/gke-nodepool}'` then `gcloud container node-pools describe <pool> --cluster=<cluster> --location=<location> --project=<project> --format='value(config.workloadMetadataConfig.mode)'` | `GKE_METADATA` (Autopilot enforces `GKE_METADATA` automatically). `GCE_METADATA` or empty fails closed for WIF and falls back to the node GSA.                                                                                                                                                                                                                                                                                                                             |
| **Hop 3** | Pod `serviceAccountName`                                                     | `kubectl get pod/<pod> -n <ns> -o jsonpath='{.spec.serviceAccountName}{"\n"}{.spec.automountServiceAccountToken}'`                                                                                                                                               | Matches the intended KSA (not blank or `default` unless intended). Note: `automountServiceAccountToken: false` does **not** break GKE WIF over `gke-metadata-server` (which maps Pod IP to `serviceAccountName`) and is recommended when the pod does not call the Kubernetes API; it only blocks in-cluster Kubernetes API calls or custom OIDC/token-file SDKs reading `/var/run/secrets/kubernetes.io/serviceaccount/token` unless a projected token volume is mounted. |
| **Hop 4** | KSA `iam.gke.io/gcp-service-account` annotation                              | `kubectl get sa/<ksa> -n <ns> -o json`                                                                                                                                                                                                                           | **Legacy GSA impersonation**: equals `<gsa>@<gsa-project>.iam.gserviceaccount.com` (exact spelling, no whitespace). **Direct binding**: annotation must be absent; a leftover annotation triggers unintended impersonation.                                                                                                                                                                                                                                                |
| **Hop 5** | GSA `roles/iam.workloadIdentityUser` / `Principal` or `PrincipalSet` binding | `gcloud iam service-accounts get-iam-policy <gsa>@<gsa-project>.iam.gserviceaccount.com --format=json` (if refused by the install gate, hand off to operator)                                                                                                    | **Legacy GSA**: `roles/iam.workloadIdentityUser` binds `serviceAccount:<POOL>[<ns>/<ksa>]` (or `principal://iam.googleapis.com/projects/<NUM>/locations/global/workloadIdentityPools/<POOL>/subject/ns/<ns>/sa/<ksa>`). **Direct binding**: check `principal://.../subject/ns/<ns>/sa/<ksa>` or `principalSet://.../namespace/<ns>` on the target resource in Hop 6 (prefer single-KSA `principal://` over broad `principalSet://`).                                       |
| **Hop 6** | Target GCP resource IAM & Org Policy                                         | `gcloud projects get-iam-policy <target-project> --format=json` (or bucket/secret/resource-level policy; note `gcloud asset search-all-iam-policies` may be withheld by the install gate - hand off if refused)                                                  | Active principal (GSA for legacy, KSA `principal://` for direct) holds the exact role required by the failing API on the target resource, and no IAM Deny policy, IAM Condition mismatch, Org Policy (for example `iam.allowedPolicyMemberDomains`), or VPC Service Controls perimeter blocks it.                                                                                                                                                                          |

For a bootstrap comparison, construct the expected member from the observed pool, the **controller Pod namespace** (not the namespace it reconciles) and `spec.serviceAccountName`. The KSA annotation and a healthy `ConfigConnectorContext` establish configuration, not successful impersonation. Report matching roles and extra members when the corresponding scoped IAM policies and bootstrap declarations were inspected. Distinguish an extra binding from proof of disuse; check the referenced identity before calling it stale. Establish actual API use from a corresponding audit event or equivalent runtime evidence. Mark only unchecked claims unverified. Report a denied read only for the operation that returned the denial.

Note the exact principal identifier syntax for `<PROJECT_ID>.svc.id.goog`:

- Legacy impersonation member on GSA: `serviceAccount:<POOL>[<NAMESPACE>/<KSA>]`
- Single-KSA direct binding: `principal://iam.googleapis.com/projects/<PROJECT_NUMBER>/locations/global/workloadIdentityPools/<POOL>/subject/ns/<NAMESPACE>/sa/<KSA>`
- Namespace-wide direct binding (broad; warn on blast radius): `principalSet://iam.googleapis.com/projects/<PROJECT_NUMBER>/locations/global/workloadIdentityPools/<POOL>/namespace/<NAMESPACE>`
- Pool-wide direct binding (widest; avoid): `principalSet://iam.googleapis.com/projects/<PROJECT_NUMBER>/locations/global/workloadIdentityPools/<POOL>/*`

## 3. Critical Edge Cases

### A. `initContainer` Metadata-Server Race

- `gke-metadata-server` (DaemonSet in `kube-system`) intercepts `169.254.169.254` per node and can take a few seconds after Pod creation to register the new Pod's IP-to-KSA mapping.
- An `initContainer` (or fast-booting app) that calls `169.254.169.254` immediately on startup can fail with `403`, `404`, connection refused, or `could not find default credentials`, while later probes or retries succeed.
- Check `gke-metadata-server` pod health on the same node (`kubectl get pods -n kube-system -l k8s-app=gke-metadata-server -o wide`; note >3,000 KSAs can cause `gke-metadata-server` OOMKills), pod `NetworkPolicy` (must allow egress to `169.254.169.254/32` TCP 80 on Dataplane V2, `169.254.169.252/32` TCP 988 on legacy, and `sts.googleapis.com` TCP 443), and `initContainer` logs/exit timestamps relative to pod `startTime`.
- **Fix (in GitOps PR)**: add bounded exponential backoff/retry to the `initContainer` or app auth step, or prepend a lightweight wait `initContainer` polling `http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/email` with `-H "Metadata-Flavor: Google"` (never print or log the `/token` response!). If DNS is slow, set `GCE_METADATA_HOST=169.254.169.254`.

### B. Pod Restart Required

- Compare `pod.status.startTime` (and `metadata.creationTimestamp`) against the timestamp of the KSA annotation, `Deployment` `serviceAccountName`, or node-pool change (when `require_pod_restart_check: true`).
- `spec.serviceAccountName` is immutable on a running Pod; existing pods never pick up a `Deployment` template change until recreated.
- Even when a KSA annotation or IAM binding is updated in place, running pods can hold cached OAuth2 access tokens (up to ~1 hour) or cached client/metadata-server credentials. Flag an **un-restarted pod** whenever `pod.startTime` predates the identity change, and include the unexecuted command `kubectl rollout restart deployment/<name> -n <ns>` (**NOT EXECUTED**).

### C. Silent Node-GSA Fallback

- If Hop 2 is `GCE_METADATA` (or Hop 1 is empty), pods talk directly to the Compute Engine metadata server and inherit the node's service account (`<number>-compute@developer.gserviceaccount.com` or custom node SA).
- Never recommend granting application roles to the node SA or editing KSA annotations to "work around" `GCE_METADATA`.
- State clearly that KSA annotations and GSA IAM bindings are **ruled out** as the cause until Hop 2 is `GKE_METADATA`. Note that changing `workloadMetadataConfig.mode` to `GKE_METADATA` on an existing Standard node pool recreates nodes and disrupts running workloads.

### D. Fleet WIF Namespace-Sameness Warning

- When `check_fleet_sameness: true` and the cluster belongs to a GKE Fleet sharing `<HOST_PROJECT_ID>.svc.id.goog`, warn explicitly about **namespace sameness**:
  - Every cluster registered to the same Fleet with a matching `<namespace>/<ksa>` mints the **same** IAM principal (`<HOST_PROJECT_ID>.svc.id.goog[<namespace>/<ksa>]`).
  - If dev, staging, sandbox, or untrusted clusters are registered to the same Fleet as production, **any** workload running as `<namespace>/<ksa>` in a dev/staging cluster inherits the exact same production GSA/IAM permissions (high cross-cluster blast radius).
  - Using `principalSet://.../namespace/<namespace>` widens the blast radius further to **every** KSA in that namespace across **every** Fleet cluster.
  - Recommend separating production and non-production clusters into **separate Fleets** (separate host projects / WI pools), avoiding broad `principalSet://.../namespace/...` grants (use single-KSA `principal://.../subject/ns/<ns>/sa/<ksa>` instead), isolating privileged KSAs/namespaces, and enforcing RBAC/policy guardrails before granting sensitive roles.

## 4. Minimal Fix PR Templates

Match the repository's native IaC format. Emit **one** minimal snippet (do not duplicate both Terraform and KCC unless requested; mention the alternative in one short sentence). Always prefer **additive** IAM resources (`IAMPolicyMember`, `google_service_account_iam_member`) over authoritative `*_policy` or `*_binding` resources so sibling bindings are never wiped.

### Hop 4: KSA Annotation Patch (Legacy GSA Impersonation)

```yaml
apiVersion: v1
kind: ServiceAccount
metadata:
  name: <ksa>
  namespace: <ns>
  annotations:
    iam.gke.io/gcp-service-account: <gsa>@<gsa-project>.iam.gserviceaccount.com
```

(If removing a stray annotation for direct binding, delete that key rather than setting an empty string.)

### Hop 5: Config Connector `IAMPolicyMember` (GSA Impersonation)

```yaml
apiVersion: iam.cnrm.cloud.google.com/v1beta1
kind: IAMPolicyMember
metadata:
  name: <ksa>-wif-user
  namespace: <cnrm-ns>
spec:
  member: serviceAccount:<POOL>[<ns>/<ksa>]
  role: roles/iam.workloadIdentityUser
  resourceRef:
    apiVersion: iam.cnrm.cloud.google.com/v1beta1
    kind: IAMServiceAccount
    name: <gsa-kcc-name>
```

### Hop 5: Terraform `google_service_account_iam_member`

```hcl
resource "google_service_account_iam_member" "workload_identity_user" {
  service_account_id = "projects/<gsa-project>/serviceAccounts/<gsa>@<gsa-project>.iam.gserviceaccount.com"
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:<POOL>[<ns>/<ksa>]"
}
```
