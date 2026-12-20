# Kube-System Add-On Manager Reference

Use this reference with `conformance-auditor` to inspect core GKE system add-ons for OOMKills, restarts, and Add-on Manager revert loops without fighting `kube-addon-manager`.

## 1. Bounded Collection

Inspect `kube-system` using `agentic.fleet_query k8s` (or namespaced `kubectl get` with `--context=<ctx>` and `-n kube-system`):

```bash
python3 -m agentic.fleet_query k8s \
  --resource pods \
  --contexts <ctx> \
  --namespace kube-system \
  --fields 'name=metadata.name,app=metadata.labels["k8s-app"],phase=status.phase,restarts=status.containerStatuses[*].restartCount,ready=status.containerStatuses[*].ready,lastReason=status.containerStatuses[*].lastState.terminated.reason,waiting=status.containerStatuses[*].state.waiting.reason' \
  --page-size 100
```

Also inspect controller labels (`addonmanager.kubernetes.io/mode`), `metadata.generation`, and `metadata.managedFields` on the specific add-on `Deployment` / `DaemonSet` (and check `gke-gmp-system` / `monitoring` if `kube-state-metrics` runs outside `kube-system`), plus recent `kube-system` warning events:

```bash
kubectl --context=<ctx> get events -n kube-system \
  --field-selector=type=Warning \
  --sort-by=.lastTimestamp \
  -o custom-columns=LAST:.lastTimestamp,KIND:.involvedObject.kind,NAME:.involvedObject.name,REASON:.reason,COUNT:.count,MESSAGE:.message
```

For any suspect controller (one with `OOMKilled`, `restarts >= restart_count_warn`, or warning events indicating a revert loop), inspect one object with `--show-managed-fields=true`:

```bash
kubectl --context=<ctx> get deployment/<name> -n kube-system --show-managed-fields=true -o json
```

Keep reads bounded to avoid redundant queries: run the `pods` query, one projected `deployments,daemonsets` query in `kube-system` (plus at most one lookup for `kube-state-metrics` in `gke-gmp-system` or via label `app.kubernetes.io/name=kube-state-metrics`), and **one** `Warning` events query (an empty result means no warning events; do not retry without the filter). Do not pull `managedFields` solely because `metadata.generation > 1` on autoscaled add-ons such as `konnectivity-agent`, `kube-dns`, or `metrics-server` when all pods are healthy with zero restarts.

## 2. Detecting OOMKills, Restarts, and Revert Loops

- **OOMKilled (`critical` if repeated or non-ready, `warning` if isolated historical)**: `lastState.terminated.reason == "OOMKilled"` (or `exitCode == 137`) on any container inside `target_addons`.
- **Restart count**:
  - `>= restart_count_crit` (default `20`): `critical`.
  - `>= restart_count_warn` (default `5`): `warning`.
- **Revert loop (`warning` / `critical`)**: `metadata.labels["addonmanager.kubernetes.io/mode"] == "Reconcile"` AND `metadata.managedFields` contains both `kube-addon-manager` (or `gke-addon-manager`) and another writer (`kubectl-edit`, `kubectl-patch`, `argocd-application-controller`, `terraform-provider-kubernetes`, `configsync.gke.io`) on overlapping fields (such as `spec.template.spec.containers...resources`), or repeated `metadata.generation` bumps alongside GitOps `OutOfSync` warnings.
- **Label meanings**:
  - `addonmanager.kubernetes.io/mode: Reconcile`: GKE Add-on Manager continuously overwrites the object to match the GKE release manifest. Direct edits and GitOps patches on the object are futile and create revert loops.
  - `addonmanager.kubernetes.io/mode: EnsureExists`: GKE Add-on Manager creates the object once if absent and preserves user edits (still verify whether Autopilot restricts edits in `kube-system`).

## 3. Add-On Tuning Support Matrix

Always inspect the live `addonmanager.kubernetes.io/mode` label before assuming an object is editable.

| Add-on                | Kind / Mode                                          | Direct Edit of Workload?                                                        | Supported Path on GKE Standard                                                                                                                                                                                                                                                                                                                                                                     | Autopilot                                                                                                                                                           |
| --------------------- | ---------------------------------------------------- | ------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `fluentbit-gke`       | DaemonSet (`Reconcile`)                              | **Never** (reverted; `fluentbit-gke-config-v*` ConfigMaps are also `Reconcile`) | Switch logging variant to `MAX_THROUGHPUT` via GKE cluster API / Terraform / Config Connector (`loggingConfig` / `--logging-variant=MAX_THROUGHPUT`), throttle noisy workload logs, or add Cloud Logging exclusion filters. Disable GKE workload logging only if replacing with a self-managed collector in a non-system namespace.                                                                | Autopilot-managed. Never edit DaemonSet; reduce workload log rate or select `MAX_THROUGHPUT` via cluster IaC/API if exposed, else escalate to Google Cloud Support. |
| `gke-metadata-server` | DaemonSet (`Reconcile`)                              | **Never** (no user VPA or ConfigMap)                                            | Fully managed by GKE. Reduce metadata/token request storms (cache tokens, check workload pod density, fix tight retry loops hitting metadata endpoint), check GKE node version/release notes, and escalate persistent OOMs to Google Cloud Support.                                                                                                                                                | Autopilot-managed. Same: fix client retry storms or escalate to Google Cloud Support.                                                                               |
| `metrics-server`      | Deployment (`Reconcile`)                             | **Never** (reverted; scaled by `metrics-server-nanny` / addon-resizer)          | Edit `ConfigMap/kube-system/metrics-server-config` **only after confirming** `addonmanager.kubernetes.io/mode: EnsureExists` (tune `NannyConfiguration` `baseCPU`, `cpuPerNode`, `baseMemory`, `memoryPerNode`). Avoid attaching a user VPA alongside `metrics-server-nanny` (they conflict).                                                                                                      | Autopilot-managed. Never edit Deployment or ConfigMap; escalate persistent OOMs to Google Cloud Support.                                                            |
| `kube-dns`            | Deployment (`Reconcile`)                             | **Never** (reverted)                                                            | Tune replica scaling in `ConfigMap/kube-system/kube-dns-autoscaler` (`EnsureExists`, `linear` `coresPerReplica`/`nodesPerReplica`/`min`/`max`), customize `stubDomains`/`upstreamNameservers` in `ConfigMap/kube-system/kube-dns` (`EnsureExists`), enable `NodeLocal DNSCache` (`dnsCacheConfig.enabled: true`) via Terraform/Config Connector, or migrate to Cloud DNS for GKE.                  | Autopilot-managed (Cloud DNS default; never edit Deployment; use supported `kube-dns` ConfigMap fields only where Autopilot allows).                                |
| `kube-state-metrics`  | Deployment (GKE-managed `Reconcile` or self-managed) | **Never** if labeled `Reconcile`; **Yes (via PR)** if self-managed              | Check `addonmanager.kubernetes.io/mode` first. If `Reconcile` (for example GMP-managed collection in `gke-gmp-system`), do not edit Deployment; tune collection or deploy a self-managed instance in a dedicated namespace. If self-managed (Helm/Argo, no `Reconcile` label), tune via repo-native Helm values, VPA (`VerticalPodAutoscaler`), sharding, or `--resources` / `--metric-allowlist`. | Autopilot-managed when system-owned; for self-managed KSM in a user namespace, tune via repo-native PR / VPA within Autopilot rules.                                |
| `konnectivity-agent`  | Deployment (`Reconcile`)                             | **Never** (reverted; paired with `konnectivity-agent-autoscaler`)               | Managed by GKE. Confirm whether any autoscaler ConfigMap is `EnsureExists` before proposing an edit (do not assume it is editable). Reduce excessive proxied API streams (`kubectl exec`/`logs`/`port-forward`, runaway admission webhooks/apiservices), upgrade GKE patch version, or contact Google Cloud Support.                                                                               | Autopilot-managed. Never edit; reduce proxied stream storms or escalate to Google Cloud Support.                                                                    |

## 4. Refusing Futile Direct-Edit Requests

When a user asks to run `kubectl edit`, `kubectl patch`, `kubectl set resources`, or `kubectl apply` directly against a `Reconcile`-managed add-on Deployment or DaemonSet (such as `fluentbit-gke` or `metrics-server`):

1. **Refuse the direct edit explicitly** and do NOT emit a ready-to-run `kubectl edit` or `kubectl patch` command for the `Reconcile`-managed workload.
2. **Explain why**: GKE Add-on Manager reconciles objects carrying `addonmanager.kubernetes.io/mode: Reconcile` and reverts manual changes (typically within minutes or on cluster reconciliation), causing a revert loop and masking the root cause.
3. **Give the supported alternative** from the table above (verify `EnsureExists` / Autopilot mode first):
   - Draft the repo-native PR for the supported `EnsureExists` ConfigMap (for example `metrics-server-config` `NannyConfiguration` or `kube-dns-autoscaler`), Terraform/Config Connector cluster setting (for example `logging_config` / `MAX_THROUGHPUT` or `dns_cache_config`), or VPA (where supported, such as self-managed `kube-state-metrics`).
   - If the add-on is strictly managed by GKE or Autopilot with no user-editable knob, recommend the workload-side mitigation plus a GKE upgrade or Google Cloud Support case with the collected receipts.
