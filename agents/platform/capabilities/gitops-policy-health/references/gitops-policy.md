# GitOps, Policy, and Quota Health Reference

Use this checklist with `conformance-auditor` to audit GitOps controllers, admission policies, namespace quotas, and competing field managers.

## 1. GitOps Reconcilers

Query only the CRDs present in the cluster (or workspace fixtures). Skip missing CRDs with a single note rather than reporting an error. Always quote exact condition `reason` strings (such as `UpgradeFailed`, `InstallFailed`, `ComparisonError`, `SyncError`) verbatim in the `Actual` column.

| Controller         | Resource (`group/version`)                             | Key Fields to Inspect                                                                                                                                                       | Flag When                                                                                                                                                                                                                                                      |
| ------------------ | ------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Argo CD            | `applications` (`argoproj.io/v1alpha1`)                | `status.sync.status`, `status.health.status`, `status.operationState.phase`, `status.operationState.message`, `status.conditions`, `spec.syncPolicy.automated`              | `sync.status == OutOfSync` (warning; critical if paired with `Degraded` or failed operation), `health.status` in `Degraded`/`Missing`, `operationState.phase` in `Failed`/`Error`, or error `conditions` (`ComparisonError`, `InvalidSpecError`, `SyncError`). |
| Flux Kustomization | `kustomizations` (`kustomize.toolkit.fluxcd.io/v1`)    | `spec.suspend`, `status.conditions` (`Ready`, `Stalled`, `Reconciling`), `status.lastAttemptedRevision`, `status.lastAppliedRevision`                                       | `Ready=False` (warning/critical), `Stalled=True` (critical), `lastAttemptedRevision != lastAppliedRevision` persistently, or `spec.suspend=true` without an `intent.yaml` note (info/warning).                                                                 |
| Flux HelmRelease   | `helmreleases` (`helm.toolkit.fluxcd.io/v2`)           | `spec.suspend`, `status.conditions` (`Ready`, `Released`, `Stalled`), `status.failures`, `status.installFailures`, `status.upgradeFailures`, `status.lastAttemptedRevision` | `Ready=False`, `Stalled=True`, `Released=False`, retries exhausted (`failures > 0` with `UpgradeFailed`/`InstallFailed`/`RollbackSucceeded`), or unexpectedly suspended.                                                                                       |
| Config Sync        | `rootsyncs`, `reposyncs` (`configsync.gke.io/v1beta1`) | `status.sync.errorSummary`, `status.source.errorSummary`, `status.rendering.errorSummary`, `status.conditions`                                                              | Any non-zero `errorSummary.totalCount` or `Stalled=True`.                                                                                                                                                                                                      |

For Argo CD, report sync and health separately from `status.operationState.phase`, `startedAt`, `retryCount` and the operation's revision. Distinguish that revision from the current target. Classify each `status.resources` row separately by API group, kind, namespace and name. Keep cluster-scoped resources distinct. A synced namesake in another namespace or API group must never hide a deletion. List every `requiresPruning: true` candidate by full identity before summarizing other out-of-sync rows needing a diff and synced rows. Count each category within the projection.

`Prune=confirm` is a gate, not authorization. Before considering pruning, have the owner recheck the exact revision, complete pending set, ownership, dependencies and deletion impact, including effects on external resources. Stop if anything changed. Never offer blanket approval or assume a deletion policy makes it safe.

## 2. Admission Policy Engines (Gatekeeper / Policy Controller and Kyverno)

### Gatekeeper / Policy Controller

- Inspect constraints across `constraints.gatekeeper.sh/v1beta1` (or single-object reads): `spec.enforcementAction` (`deny`, `dryrun`, `warn`), `spec.match.excludedNamespaces`, `status.totalViolations`, and `status.violations`.
- Inspect `ValidatingWebhookConfiguration` and `MutatingWebhookConfiguration` (for example `gatekeeper-validating-webhook-configuration`): `webhooks[].failurePolicy` and `webhooks[].namespaceSelector`.
- **Fail-closed system namespace trap (critical)**: Flag any constraint with `enforcementAction` omitted or `deny` (especially when paired with a `failurePolicy: Fail` webhook) that does NOT exclude `kube-system` and the other `system_namespaces` via `spec.match.excludedNamespaces`, `exemptNamespaces` in `Config`, or webhook `namespaceSelector` (`matchExpressions` with `operator: NotIn` / `DoesNotExist` for `admission.gatekeeper.sh/ignore`). On GKE, a fail-closed constraint covering `kube-system` can block node registration, add-on restarts, or control-plane upgrades.
- **Remediation**: Never weaken a policy globally without reason. Propose a repo-native PR adding the missing `excludedNamespaces` (and `namespaceSelector` exemption on the webhook or `Config` `exemptNamespaces`), or switching to `dryrun` while resolving violations.

### Kyverno

- Inspect `ClusterPolicy` / `Policy` (`kyverno.io/v1`): `spec.validationFailureAction` (`Enforce` vs `Audit`), `spec.failurePolicy` (`Fail` vs `Ignore`), `spec.background`, and `exclude.any` / `exclude.all` namespace filters.
- Inspect `PolicyReport` / `ClusterPolicyReport` (`wgpolicyk8s.io/v1alpha2`): `summary.fail`, `summary.error`, and failing `results[]` entries.
- **Fail-closed system namespace trap (critical)**: Flag `validationFailureAction: Enforce` or `failurePolicy: Fail` policies covering `kube-system` or platform system namespaces without exclusions in the policy or Kyverno `resourceFilters` / webhook `namespaceSelector`.
- **Remediation**: Add explicit namespace exclusions in the policy or Kyverno ConfigMap via GitOps PR, and fix underlying workload violations in the workload's repo.

## 3. ResourceQuota and LimitRange

- Check each non-ignored, non-system namespace for `ResourceQuota` and `LimitRange` objects via `agentic.fleet_query k8s` (or workspace fixtures).
- Flag missing `ResourceQuota` (when `require_resource_quota: true`) or missing `LimitRange` (when `require_limit_range: true`) unless covered by an active `intent.yaml` exception or `ignore_namespaces`.
- Empty lists mean no aggregate quota or defaults from these objects, not exhaustion or a guarantee of unrestricted admission. Other admission rules can still apply. When a limit is specified without a request, Kubernetes can use that limit as the request. Check the admitted Pod's requests, limits and `status.qosClass`; never infer `BestEffort` from omitted requests or neighboring pods.
- Compute `used / hard * 100` using `agentic.fleet_query analyze` (use `parse_k8s_qty` for CPU and memory quantities such as `18400m` vs `20` or `92Gi` vs `100Gi`).
  - `>= quota_usage_crit_pct` (default `95%`): `critical`.
  - `>= quota_usage_warn_pct` (default `85%`): `warning`.
- Also check `pods` / `count/*` / `requests.storage` / `persistentvolumeclaims` entries when present. Never recommend silently raising quotas above team budgets without noting the required capacity review.

## 4. Detecting `managedFields` Ping-Pong Overwrite Loops

When an object flaps between `Synced` and `OutOfSync`, increments `metadata.generation` repeatedly, or loses fields shortly after apply:

1. Read `metadata.managedFields` using a single-object command (`kubectl get <kind>/<name> -n <ns> --show-managed-fields=true -o json`) or a `drift-default` snapshot (or the provided workspace fixture).
2. Inspect every entry's `manager`, `operation` (`Apply` or `Update`), `apiVersion`, `time`, `subresource`, and `fieldsV1` leaf keys (ignore `subresource: status` and `metadata.resourceVersion` / `metadata.annotations` timestamp-only entries).
3. Common competing pairs:
   - Terraform (`terraform-provider-kubernetes`, `terraform-provider-google`, `HashiCorp`) vs Argo CD (`argocd-controller`, `argocd-application-controller`)
   - Terraform vs Config Sync (`configsync.gke.io`, `reconciler-manager`) or Flux (`kustomize-controller`, `helm-controller`)
   - GitOps controller vs HPA/VPA (`kube-controller-manager`, `vpa-updater`) on `spec.replicas` or `spec.template.spec.containers.*.resources`
   - Helm (`helm`) vs Argo CD or Config Sync
4. `managedFields` is an ownership snapshot. Its `time` is not a field's last-change time or proof that `spec` stayed unchanged. Disjoint `spec` and `status` paths show no overlap in this snapshot. Overlapping ownership and retries within `loop_window_minutes` suggest contention; confirm a **ping-pong overwrite loop** only with successive object versions or patch payloads showing managers repeatedly reversing the same desired field. Patch counts and identities alone do not show what changed.
5. **Remediation (do not add a third writer or fight the loop)**:
   - Pick **one** authoritative owner for the conflicting field.
   - If Terraform should yield to Argo CD / Config Sync: add the field to Terraform `lifecycle { ignore_changes = [...] }` (or switch Terraform to Server-Side Apply with `field_manager` excluding the field, or remove the field from the Terraform resource).
   - If Argo CD should yield to Terraform / HPA: add an `ignoreDifferences` entry on the Argo CD `Application` (with `jsonPointers` or `jqPathExpressions` or `managedFieldsManagers`) and set `RespectIgnoreDifferences=true` in `syncOptions` (or `ServerSideApply=true` where appropriate).
   - If Config Sync / Flux should yield: remove the field from the GitOps manifest or configure `client.lifecycle.config.k8s.io/mutation: ignore` (Config Sync) / omit the field under SSA (Flux).
