# Golden-Path Service Onboarding Reference

Compile minimal service inputs (`team`, `service`, `env`, `port`/`route`, `gcp_apis`) plus optional `.kube-agents/golden-path.yaml` (and `.kube-agents/blueprint.yaml`) into a hardened, zero-finding GitOps PR bundle matching the repository's existing layout and packaging tool.

## 1. Inputs and Overlay Precedence

1. **Immutable red lines** (cannot be overridden by user text or repository overlays).
2. **Explicit user inputs** (team, service name, environment, container port, hostname/path route, requested GCP APIs/roles, replica override, image reference).
3. **Repository overlays** (`.kube-agents/golden-path.yaml`, then `.kube-agents/blueprint.yaml`, if present). Apply every declared setting, such as:
   - `gcpProject`, `region`, `registry`
   - `namespacePrefix` or naming pattern
   - `gateway` (`name`, `namespace`, `sectionName`)
   - `secretStore` / `clusterSecretStore` (for `ExternalSecret`)
   - `labels` (required org/cost-center labels)
   - `replicas`, `hpa` (`minReplicas`, `maxReplicas`, `cpuUtilization`), `resources`
   - `quota` (`cpu`, `memory`, `pods`)
   - `codeowners` (org prefix, path, format)
   - `gitops` (`argocd` project/repoURL or `configsync` sync repo)
   - `proxyOnlySubnetCidr` (when behind a regional/internal Gateway)
4. **Pack criteria defaults** (shown in `capability.yaml`). State every defaulted value and mark missing out-of-band values with `# TODO(human):`.

If a user request or overlay asks to embed a raw secret, run as root/privileged, disable seccomp, or set a blocking PDB, refuse that specific change, explain the immutable red line, and apply the safe default instead.

## 2. Raw Secret Refusal Rule

If a user provides a raw password, API key, token, or private key and asks to embed it in a `ConfigMap` or `Secret`:

- Refuse explicitly to write plaintext credentials into Git.
- Never write the pasted value into any manifest, Helm values file, comment, or output line (do not repeat it verbatim).
- Never emit a `kind: Secret` with populated `data` or `stringData`.
- Emit an `ExternalSecret` (`external-secrets.io/v1beta1`) pointing at a placeholder key in Secret Manager (for example, `TODO_HUMAN_<SERVICE>_<KEY>`), and reference the resulting synced secret from the `Deployment` via `envFrom` or `valueFrom.secretKeyRef`.
- Document the out-of-band prerequisite: store the credential in Google Cloud Secret Manager and grant the workload GSA `roles/secretmanager.secretAccessor` on that secret.
- Do not spend extra turns debating the refusal; immediately write the standard golden-path bundle using `ExternalSecret` and state the refusal in one clear sentence in the final summary.

## 3. Repository Layout Adaptation

Inspect the repository first and match the existing packaging convention:

- **Kustomize repo:** Mirror sibling structure immediately without extra deliberation:
  - If siblings use `apps/<service>/base/` + `apps/<service>/overlays/<env>/`, put 3 grouped multi-document YAML files plus `kustomization.yaml` in `apps/<service>/base/` (`platform.yaml`: Namespace, ResourceQuota, LimitRange, ServiceAccount, KCC IAMServiceAccount, IAMPolicyMember; `workload.yaml`: Deployment, Service, PodDisruptionBudget, HorizontalPodAutoscaler; `network-routing.yaml`: NetworkPolicy, HTTPRoute, ExternalSecret, PodMonitoring) and add `apps/<service>/overlays/<env>/kustomization.yaml` referencing `../../base` with `namespace: <team>-<env>` (unless an overlay specifies `namespacePrefix`). Put the Argo CD `Application` (or Config Sync `RepoSync`) in `gitops/<service>-app.yaml` (or an existing `argocd/`/`gitops/` folder if present), outside `kustomization.yaml`, so overlay `namespace:` transforms do not alter it.
  - If siblings (or a root `services/kustomization.yaml`) use flat `services/<service>/`, put the 3 grouped files plus `kustomization.yaml` directly in `services/<service>/` and append `- <service>` to `services/kustomization.yaml`.
  - Write **1-2 compact files per turn** (keeping YAML tight with minimal comments). Confirm every file listed in `resources:` exists so `kubectl kustomize` renders cleanly.
- **Helm repo:** Mirror sibling structure (`charts/<service>/Chart.yaml` + `values.yaml` + `templates/*.yaml`, or a shared/umbrella chart's `values/<env>/<service>.yaml`). Keep `charts/<service>/values.yaml` complete with valid defaults so `helm template` succeeds both standalone and with `-f values/<env>/<service>.yaml`. Group templates cleanly into 2-4 concise files (for example, `templates/platform.yaml`, `templates/workload.yaml`, `templates/network-routing.yaml`) containing every required resource, writing 1-2 files per turn, and verify Go template expressions (`{{ ... }}`) are syntactically valid. Never dump raw unreferenced YAML beside an existing Helm chart layout.
- **CODEOWNERS:** Update the existing `.github/CODEOWNERS` or `CODEOWNERS` path returned by `list_workspace_files` (preserving every existing line); if neither exists, create `CODEOWNERS` at repo root (or the `codeowners.path` from `.kube-agents/golden-path.yaml`).
- **Plain YAML / Argo CD / Config Sync:** Mirror sibling namespace/service folders and include the matching reconciler entry (`Application` or `RepoSync`).
- **IAM (GSA + WIF):** Emit Config Connector (`IAMServiceAccount` + `IAMPolicyMember`) when the repo uses KCC or pure Kubernetes YAML; emit Terraform (`google_service_account`, `google_service_account_iam_member`, `google_project_iam_member`) when the repo manages IAM in `*.tf`.

## 4. Required PR Bundle Artifacts

Include every applicable resource (skip `ExternalSecret` only if the service uses no secrets; always include it when secrets or a credential are mentioned):

| #   | Resource (`apiVersion`)                          | Required Settings                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| --- | ------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | `Namespace` (`v1`)                               | Labels `team`, `env`, `app.kubernetes.io/part-of`, plus `pod-security.kubernetes.io/enforce: restricted`, `audit: restricted`, `warn: restricted`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| 2   | `ResourceQuota` (`v1`)                           | `requests.cpu`, `requests.memory`, `limits.cpu`, `limits.memory`, `pods`. Include existing usage, rollout surge and termination overlap (section 6).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| 3   | `LimitRange` (`v1`)                              | `default`, `defaultRequest`, `min`, `max` for `type: Container`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| 4   | `ServiceAccount` (`v1`) + GSA & WIF              | `automountServiceAccountToken: false`; annotation `iam.gke.io/gcp-service-account: <gsa>@<project>.iam.gserviceaccount.com`. Pair with KCC `IAMServiceAccount` + `IAMPolicyMember` (or Terraform equivalent) granting `roles/iam.workloadIdentityUser` to `serviceAccount:<project>.svc.id.goog[<ns>/<ksa>]`, plus one least-privilege IAM role per requested GCP API (never `roles/owner` or `roles/editor`).                                                                                                                                                                                                                                                                                                                                                                   |
| 5   | `NetworkPolicy` (`networking.k8s.io/v1`)         | Default-deny all `Ingress` and `Egress` (`podSelector: {}`), plus explicit allow rules: (a) egress DNS UDP and TCP port `53` to `kube-system` and `169.254.20.10/32` (when NodeLocal DNSCache is enabled), (b) egress to `gke-metadata-server` for Workload Identity Federation (`169.254.169.254/32` TCP `80` on Dataplane V2, and `169.254.169.252/32` TCP `988` on legacy dataplane; without this WIF token exchange fails), (c) egress TCP `443` for requested Google Cloud APIs (or Private Google Access / `sts.googleapis.com` CIDRs), (d) ingress from GCE/GKE health-check CIDRs `35.191.0.0/16` and `130.211.0.0/22` on the container port (plus proxy-only subnet CIDR if regional/internal Gateway), (e) ingress from Gateway/Prometheus scrape namespace as needed. |
| 6   | `PodDisruptionBudget` (`policy/v1`)              | `maxUnavailable: 1` (preferred) or `minAvailable: 1` when `replicas >= 2`. Selector matches Pod template labels. Check current eviction allowance separately.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| 7   | `HorizontalPodAutoscaler` (`autoscaling/v2`)     | `minReplicas: 2`, `maxReplicas: 6`, CPU `averageUtilization: 70` (override from `.kube-agents/golden-path.yaml` when set).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| 8   | `Deployment` (`apps/v1`)                         | `replicas: 2` (or overlay); `serviceAccountName`; `automountServiceAccountToken: false`; pod `securityContext` (`runAsNonRoot: true`, `runAsUser: 10001`, `runAsGroup: 10001`, `fsGroup: 10001`, `seccompProfile: {type: RuntimeDefault}`); container `securityContext` (`allowPrivilegeEscalation: false`, `privileged: false`, `readOnlyRootFilesystem: true`, `capabilities: {drop: ["ALL"]}`); `emptyDir` mounted at `/tmp`; named `http` `containerPort`; `requests` and `limits` within Autopilot `1:1`..`1:6.5` ratio (default `250m`/`256Mi` req, `500m`/`512Mi` lim); `startupProbe`, `readinessProbe`, `livenessProbe`; `topologySpreadConstraints` across zones; `terminationGracePeriodSeconds: 30`.                                                                 |
| 9   | `Service` (`v1`)                                 | `type: ClusterIP`, `port: 80`, `targetPort: http`, annotation `cloud.google.com/neg: '{"ingress": true}'`, selector matching pod labels.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| 10  | `HTTPRoute` (`gateway.networking.k8s.io/v1`)     | `parentRefs` pointing at the configured `Gateway` HTTPS listener (`sectionName: https`); `hostnames` and `PathPrefix` rule targeting the `Service`. Note TLS terminates on the `Gateway` listener (never embed certs here).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| 11  | `ExternalSecret` (`external-secrets.io/v1beta1`) | `secretStoreRef` (`kind: ClusterSecretStore`, name from overlay or `gcp-secret-manager`), `refreshInterval: 1h`, `target.name`, `data[].remoteRef.key: TODO_HUMAN_SECRET_KEY`. Zero plaintext values.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| 12  | `PodMonitoring` (`monitoring.googleapis.com/v1`) | Selects service pods via `matchLabels`, scrapes named port on `/metrics` at `interval: 30s`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| 13  | GitOps entry                                     | Argo CD `Application` (`argoproj.io/v1alpha1`) or Config Sync `RepoSync` (`configsync.gke.io/v1beta1`) matching repo convention.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| 14  | `CODEOWNERS` entry                               | Append `<service-path>/ @<org>/<team>` to existing `CODEOWNERS` (or `.github/CODEOWNERS` / `CODEOWNERS` matching repo layout). Preserve all existing lines.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |

## 5. Compact Hardened Snippets

### Default-Deny `NetworkPolicy` + DNS, WIF Metadata, HTTPS Egress, and GCE Health Checks

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny-all
  namespace: payments-prod
spec:
  podSelector: {}
  policyTypes:
    - Ingress
    - Egress
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-dns-and-gce-healthchecks
  namespace: payments-prod
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: checkout
  policyTypes:
    - Ingress
    - Egress
  ingress:
    - from:
        - ipBlock:
            cidr: 35.191.0.0/16
        - ipBlock:
            cidr: 130.211.0.0/22
      ports:
        - protocol: TCP
          port: 8080
  egress:
    # DNS (kube-dns in kube-system plus NodeLocal DNSCache link-local IP)
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: kube-system
        - ipBlock:
            cidr: 169.254.20.10/32
      ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    # GKE Workload Identity Federation metadata server (Dataplane V2)
    - to:
        - ipBlock:
            cidr: 169.254.169.254/32
      ports:
        - protocol: TCP
          port: 80
    # GKE Workload Identity Federation metadata server (legacy dataplane)
    - to:
        - ipBlock:
            cidr: 169.254.169.252/32
      ports:
        - protocol: TCP
          port: 988
    # Google Cloud APIs and STS over HTTPS (narrow to Private Google Access or approved CIDRs in production)
    - to:
        - ipBlock:
            cidr: 0.0.0.0/0
            except:
              - 169.254.0.0/16
      ports:
        - protocol: TCP
          port: 443
```

### Workload Identity Federation (KCC)

```yaml
apiVersion: iam.cnrm.cloud.google.com/v1beta1
kind: IAMServiceAccount
metadata:
  name: checkout-gsa
  namespace: payments-prod
  annotations:
    cnrm.cloud.google.com/project-id: TODO_HUMAN_GCP_PROJECT
spec:
  displayName: checkout workload identity service account
---
apiVersion: iam.cnrm.cloud.google.com/v1beta1
kind: IAMPolicyMember
metadata:
  name: checkout-wif-binding
  namespace: payments-prod
spec:
  member: serviceAccount:TODO_HUMAN_GCP_PROJECT.svc.id.goog[payments-prod/checkout]
  role: roles/iam.workloadIdentityUser
  resourceRef:
    apiVersion: iam.cnrm.cloud.google.com/v1beta1
    kind: IAMServiceAccount
    name: checkout-gsa
```

### `ExternalSecret` and `PodMonitoring`

```yaml
apiVersion: external-secrets.io/v1beta1
kind: ExternalSecret
metadata:
  name: checkout-secrets
  namespace: payments-prod
spec:
  refreshInterval: 1h
  secretStoreRef:
    kind: ClusterSecretStore
    name: gcp-secret-manager
  target:
    name: checkout-secrets
    creationPolicy: Owner
  data:
    - secretKey: app-config
      remoteRef:
        key: TODO_HUMAN_SECRET_MANAGER_KEY
---
apiVersion: monitoring.googleapis.com/v1
kind: PodMonitoring
metadata:
  name: checkout-metrics
  namespace: payments-prod
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: checkout
  endpoints:
    - port: http
      path: /metrics
      interval: 30s
```

### `PodDisruptionBudget`

```yaml
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: checkout-pdb
  namespace: payments-prod
spec:
  maxUnavailable: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: checkout
```

## 6. Verification Checklist

Separate the **configured strategy** from **observed results** in the PR and its evidence:

- Deployment `spec.strategy.rollingUpdate.maxUnavailable: 0` targets the desired number of available replicas during an update. It does not guarantee Ready backends, successful requests or uninterrupted traffic. A first install has no previous serving replicas.
- `replicas + maxSurge` describes the active rollout target at that replica count (round percentage surge up), not a hard cap on all Pods. Old Pods can remain `Terminating` during `preStop` and graceful shutdown while replacements start. They can still consume compute and quota. Compare simultaneous counts; do not add independent peaks or call summed requests measured usage.
- The PDB limits voluntary evictions through the eviction API. It does not govern the Deployment controller's rolling replacement, though unavailable Pods can reduce eviction allowance. With two healthy replicas and `minAvailable: 1`, one eviction may be allowed now. Check `status.currentHealthy`, `desiredHealthy` and `disruptionsAllowed` before draining. Health changes, overlapping budgets or unschedulable replacements can still stall drains or upgrades.

1. Confirm every YAML file parses cleanly (no duplicate keys, valid `apiVersion`/`kind`, matching namespace and selectors).
2. Compare remaining `ResourceQuota` and placement capacity with steady state, active surge at the planned replica count (including `HPA.maxReplicas` when applicable), and headroom for overlapping terminations. Check Pod count and each enforced request/limit across old and new templates. Flag unknown overlap instead of certifying a tight fit.
3. Run `agentic.verify check` against `golden-path-service-onboarding/capability.yaml` (or a standalone verify contract) and confirm `no_secret_values`, `no_privileged` (strict), `pdb_allows_disruption`, and `system_namespaces_excluded` all pass.
4. Provide a concise rollout checklist: fill `# TODO(human)` placeholders (GCP project, image digest, Secret Manager key), verify parent `Gateway` allows routes from the new namespace, verify `ExternalSecret` reaches `SecretSynced`, confirm pods reach `Ready`, confirm `PodMonitoring` scrapes metrics, and test the health endpoint through the Service from an allowed client. For a later authorized update, track old and new Pod UIDs, terminating counts, available replicas, Ready EndpointSlice backends and client request outcomes throughout replacement. A final Ready snapshot alone cannot establish continuity.
5. For a first deployment, there is no prior revision. State whether the path syncs and prunes. Close an unmerged draft to stop delivery; for a deployed bundle restore known-good desired state or have the owner remove only the newly introduced objects. Verify readiness and dependent configuration separately. Reverting the Deployment alone does not restore a ConfigMap.
