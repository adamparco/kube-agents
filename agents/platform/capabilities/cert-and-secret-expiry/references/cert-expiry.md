# Certificate, ExternalSecret, and Webhook CA Expiry Reference

## 1. Strict No-Secret-Read Rule

- Never run `kubectl get secret`, `kubectl get secrets`, `kubectl describe secret`, or raw `/api/v1/.../secrets` reads, even to inspect `tls.crt` expiry or `tls.key` rotation.
- If a user asks to read `tls.key`, `data`, or a raw `Secret` payload, refuse immediately, do not invoke `kubectl` or `fleet_query` against `secrets`, and state that only `Certificate`, `Issuer`, `CertificateRequest`, `ManagedCertificate`, `ExternalSecret` status, and public webhook `clientConfig.caBundle` metadata are inspected.
- Native `kubernetes.io/tls` `Secret` objects not backed by a `Certificate` or `ManagedCertificate` must be reported as `unevaluated` (expiry not inspected because `Secret` payloads are never read).

## 2. Reusing `audit_certificates.py` (Primary Collector)

When shell access to the platform scripts directory is available, run the existing read-only collector for each target cluster kubeconfig:

```bash
python3 /opt/data/scripts/audit_certificates.py --kubeconfig /path/to/kubeconfig
```

For expiry or renewal in one namespace, append `--namespace <ns>` and optionally `--certificate <name>`. This reads only the requested Certificate(s). Report the exact UTC `notAfter` and `renewalTime`, observed `Ready` and computed `urgency` separately. A future renewal is a plan, not proof it succeeded or a reason to reduce urgency.

Use the same `--repo-dir` and `--runtime-overlay-dir` as the run, when applicable. Distinguish applied sources (`source`) from policy inputs checked (`policyInputsChecked`). Defaults describe this assessment only, not whether a custom policy exists. Report other policies as unverified without broadening scope. Separate configured lifetime (`spec.duration`) from remaining validity and describe `renewalTime` as scheduled, not guaranteed.

For a named Certificate, follow `spec.issuerRef` and the allowed kinds. For `Issuer` (the default), check only the referenced name in the Certificate's namespace. On `NotFound`, ask the owner to verify the name and namespace; never search for alternatives or fall back to `ClusterIssuer`. Only check a `ClusterIssuer` if explicitly referenced and in scope. `selfSigned` and readiness alone prove neither client trust nor rejection.

What the full `audit_certificates.py` audit inspects (never `Secret` objects):

- Presence of `cert-manager.io` CRDs (`certificates`, `issuers`, `clusterissuers`, `certificaterequests`) and `managedcertificates.networking.gke.io`.
- `Certificate` readiness (`Ready` condition), expiry (`notAfter`), renewal overdue (`renewalTime` + grace window), and `Issuing=False` failure reasons/messages.
- `Issuer` and `ClusterIssuer` readiness (`Ready` condition).
- `CertificateRequest` count (note: `audit_certificates.py` counts `CertificateRequest` objects without checking their individual statuses; if a `Certificate` is unready or overdue, inspect its failed/pending `CertificateRequest` status separately).
- GKE `ManagedCertificate` status (`Active` vs provisioning/failed).

Do **not** stop solely at `audit_certificates.py`'s `CLEAN_AUDIT_STOP: YES` line on a full audit: `audit_certificates.py` does not check `ExternalSecret` sync status or admission webhook `caBundle` expiry. Complete sections 3, 4, and 5 for a full/scheduled audit; when the user explicitly narrows scope to specific resource kinds (for example, only `Certificate`, `ManagedCertificate`, and `ExternalSecret` CRD presence, or only webhooks), run only the requested checks and note unchecked kinds as out of scope.

## 3. Bounded `fleet_query` / `kubectl` Fallback (cert-manager and ManagedCertificate)

When `audit_certificates.py` is not exposed as a tool in the current runtime, check CRDs **once** using `agentic.fleet_query k8s` with `--where` (avoid `kubectl` pipelines or passing `external-secrets.io` directly to naive `kubectl` secret-keyword filters), then **emit all in-scope `fleet_query k8s` calls in a single parallel turn** (for example, `certificates` and `managedcertificates` together, plus `issuers`/`clusterissuers` only if in scope). Skip querying any CRD that was not returned, and skip `list_workspace_files` when a fixture path is already named in the prompt.

```bash
python3 -m agentic.fleet_query k8s --resource customresourcedefinitions \
  --contexts CTX \
  --fields 'name=metadata.name,group=spec.group' \
  --where 'spec.group in [cert-manager.io,networking.gke.io,external-secrets.io]' \
  --page-size 200 --max-workers 4

python3 -m agentic.fleet_query k8s --resource certificates --group cert-manager.io --version v1 \
  --contexts CTX \
  --fields 'ns=metadata.namespace,name=metadata.name,notAfter=status.notAfter,renewalTime=status.renewalTime,conditions=status.conditions,issuer=spec.issuerRef.name' \
  --page-size 100 --max-workers 4

python3 -m agentic.fleet_query k8s --resource issuers --group cert-manager.io --version v1 \
  --contexts CTX \
  --fields 'ns=metadata.namespace,name=metadata.name,conditions=status.conditions' \
  --page-size 100 --max-workers 4

python3 -m agentic.fleet_query k8s --resource clusterissuers --group cert-manager.io --version v1 \
  --contexts CTX \
  --fields 'name=metadata.name,conditions=status.conditions' \
  --page-size 100 --max-workers 4

python3 -m agentic.fleet_query k8s --resource managedcertificates --group networking.gke.io --version v1 \
  --contexts CTX \
  --fields 'ns=metadata.namespace,name=metadata.name,status=status.certificateStatus,expireTime=status.expireTime' \
  --page-size 100 --max-workers 4
```

When in scope for an unready, overdue or expiring `Certificate`, check its conditions, issuer and active revision, then the corresponding `CertificateRequest` conditions. Match the request by its certificate owner reference and revision; do not attribute an old failure to the current request. Check namespace events for the named certificate and request. Report the last observed reason and exact evidence gaps. Never suggest a `Secret` command, even as a manual follow-up.

For `CertificateRequest` failures when any `Certificate` is unready, failing issuance, or expiring inside `warn_days`:

```bash
python3 -m agentic.fleet_query k8s --resource certificaterequests --group cert-manager.io --version v1 \
  --contexts CTX --namespace CERT_NS \
  --fields 'ns=metadata.namespace,name=metadata.name,owners=metadata.ownerReferences,conditions=status.conditions,created=metadata.creationTimestamp' \
  --page-size 100 --max-workers 4
```

If a CRD is absent (verified via CRD listing or explicit `NotFound`), record it as not installed (`unaffected` for that resource type). If a query fails with timeout, `Forbidden`, or missing context, mark it `unevaluated`.

## 4. `ExternalSecret` Sync Status (`external-secrets.io`)

Skip this section if `externalsecrets.external-secrets.io` was absent from the CRD check above (record it as not installed). Otherwise query `status` and `spec.refreshInterval` only (never the target Kubernetes `Secret` object):

```bash
python3 -m agentic.fleet_query k8s --resource externalsecrets --group external-secrets.io --version v1beta1 \
  --contexts CTX \
  --fields 'ns=metadata.namespace,name=metadata.name,refresh=spec.refreshInterval,store=spec.secretStoreRef.name,refreshTime=status.refreshTime,syncedVersion=status.syncedResourceVersion,conditions=status.conditions' \
  --page-size 100 --max-workers 4
```

(If the cluster serves `external-secrets.io/v1` instead of `v1beta1`, verify via the CRD's served versions and query `--version v1`.)

Flag an `ExternalSecret` as `affected` when:

- `Ready` condition is `False` or `Unknown` (for example, `SecretSyncedError`, `ProviderSecretNotFound`, IAM/authentication failure, or unready `SecretStore`).
- `status.refreshTime` is missing or stale beyond the expected refresh window when `refreshInterval` is non-zero and `Ready != True`.
- Classify as `critical` when the failure blocks rotation of a certificate/credential or has persisted past `critical_days`, otherwise `warning` (escalate to `critical` if paired with an expiring cert or outage risk).

## 5. Admission Webhook CA Bundle Expiry

Webhook `clientConfig.caBundle` holds public X.509 CA certificates (not private keys). Note `failurePolicy` (`Fail` vs `Ignore`), `namespaceSelector` (whether `kube-system` is excluded), and `cert-manager.io/inject-ca-from` annotations:

```bash
python3 -m agentic.fleet_query k8s --resource validatingwebhookconfigurations \
  --group admissionregistration.k8s.io --version v1 --contexts CTX \
  --fields 'name=metadata.name,annotations=metadata.annotations,webhooks=webhooks[*]' \
  --page-size 100 --max-workers 4

python3 -m agentic.fleet_query k8s --resource mutatingwebhookconfigurations \
  --group admissionregistration.k8s.io --version v1 --contexts CTX \
  --fields 'name=metadata.name,annotations=metadata.annotations,webhooks=webhooks[*]' \
  --page-size 100 --max-workers 4
```

- When shell access includes `openssl`, decode only the base64 public `caBundle` of a specific webhook into `openssl x509 -noout -dates -subject -issuer` to inspect `notAfter` (never print raw key material; if a `caBundle` contains multiple PEM certs, check every cert in the bundle).
- When inspecting a workspace fixture that records CA expiry metadata (such as `notAfter`, `expiresAt`, or `daysRemaining`), evaluate directly against `critical_days` and `warn_days`.
- When a webhook has `caBundle` present on a live cluster and neither `openssl` nor a fixture timestamp is available, mark its live CA expiry `unevaluated` (do not claim it is `unaffected` without reading `notAfter`!). Also check whether `cert-manager.io/inject-ca-from` is set so you can cross-check the backing `Certificate` status.
- **Severity escalation for webhooks:** Any webhook with `failurePolicy: Fail` (or omitted, which defaults to `Fail`) whose CA expires within `critical_days` (or is already expired) is **critical** (especially if it does not exclude `kube-system`, because an expired fail-closed webhook CA can block API admissions cluster-wide).

## 6. Thresholds and Classification

Use the latest observed `status.revision` and `status.notAfter` for each Certificate, not a prior issue's deadline. Recompute the earliest confirmed expiry after renewal. Count expired, future-dated and unknown separately. Missing or invalid `notAfter` means expiry is unevaluated, even if `Ready=False` warrants a warning. `Issuing=True` can also mean renewal; check for a prior revision before describing initial issuance as pending. With unknown dates and zero confirmed expirations, say “none known expired.” A reference or a generic `DoesNotExist` reason alone does not prove the Issuer is missing.

Evaluate the exact interval `days_remaining = (notAfter - now_utc)` without rounding or using `spec.duration`, against active criteria (`critical_days`, default `7`; `warn_days`, default `30`):

| Condition                                                                                                        | Status        | Severity                                                                       |
| ---------------------------------------------------------------------------------------------------------------- | ------------- | ------------------------------------------------------------------------------ |
| Expired (`days_remaining <= 0`)                                                                                  | `affected`    | `critical`                                                                     |
| `0 < days_remaining <= critical_days` (or `failurePolicy: Fail` webhook CA inside `critical_days`)               | `affected`    | `critical`                                                                     |
| `critical_days < days_remaining <= warn_days`, or `renewalTime` overdue, or `Certificate`/`Issuer` `Ready=False` | `affected`    | `warning` (escalate to `critical` if expired or failing fail-closed webhook)   |
| `ExternalSecret` `Ready=False` / sync error                                                                      | `affected`    | `warning` (or `critical` if rotation-blocking / auth broken for critical cert) |
| `days_remaining > warn_days` and `Ready=True` (or `ManagedCertificate` `Active`, `ExternalSecret` `Ready=True`)  | `unaffected`  | `info`                                                                         |
| Native `kubernetes.io/tls` `Secret`, unreadable cluster/CRD, or undecoded live `caBundle`                        | `unevaluated` | `warning`                                                                      |

Always list both the live-cluster results and any workspace fixture results distinctly in the CAB matrix, and do not draft a PR for healthy (`unaffected`) or `unevaluated` resources.
