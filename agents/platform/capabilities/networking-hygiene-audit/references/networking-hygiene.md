# Networking and Gateway API Hygiene Reference

Use this reference with `conformance-auditor` to find silent deadlocks across `Gateway`, `HTTPRoute`, `ReferenceGrant`, `BackendConfig`, `GCPBackendPolicy`, `HealthCheckPolicy`, and GCP firewall rules.

## 1. First-Pass Collection

On a live cluster, run the existing single-pass networking auditor first:

```bash
python3 /opt/data/scripts/audit_networking.py
```

Pass `--kubeconfig <path>` when targeting a non-default kubeconfig. `audit_networking.py` inspects LoadBalancer/NodePort Services, Ingresses, Gateways, HTTPRoutes, BackendConfigs, and HealthCheckPolicies in one pass.

Follow up with targeted `agentic.fleet_query k8s` projections (or workspace fixtures) for:

- `gateways` (`gateway.networking.k8s.io/v1`): `spec.gatewayClassName`, `spec.listeners`, `spec.addresses`, `metadata.annotations`, `status.conditions`, `status.listeners`
- `httproutes` (`gateway.networking.k8s.io/v1`): `spec.parentRefs`, `spec.hostnames`, `spec.rules[*].backendRefs`, `status.parents`
- `referencegrants` (`gateway.networking.k8s.io/v1beta1`): `spec.from`, `spec.to`
- `healthcheckpolicies` (`networking.gke.io/v1`): `spec.targetRef`, `spec.default.config`, `status.ancestors`
- `gcpbackendpolicies` (`networking.gke.io/v1`): `spec.targetRef`, `spec.default`, `status.ancestors`
- `backendconfigs` (`cloud.google.com/v1`): `spec.healthCheck`, `spec.timeoutSec`, `spec.securityPolicy`
- `services` (`v1`): `spec.type`, `spec.ports`, `metadata.annotations["cloud.google.com/backend-config"]`, `metadata.annotations["cloud.google.com/neg"]`

Never read Kubernetes `Secret` objects to verify TLS certificates.

## 2. Silent Deadlock Checks

### A. Missing or Unresolved TLS Secret

- Inspect `Gateway.status.listeners[].conditions` for `ResolvedRefs: False` (reasons `InvalidCertificateRef`, `RefNotPermitted`, or message noting a missing TLS Secret) and `Programmed: False` / `Accepted: False`.
- Distinguish two causes:
  1. **Missing Secret in the same namespace** (`InvalidCertificateRef`): the referenced `spec.listeners[].tls.certificateRefs` Secret does not exist (or lacks valid `tls.crt`/`tls.key` structure). Also inspect `networking.gke.io/certmap` annotation if using Certificate Manager instead of `certificateRefs`.
  2. **Cross-namespace Secret without `ReferenceGrant`** (`RefNotPermitted`): `certificateRefs[].namespace` differs from `Gateway.metadata.namespace` and no matching `ReferenceGrant` exists in the Secret's namespace.
- **Remediation**: Never read or paste raw Secret data. Propose a GitOps PR fixing the `certificateRefs` name/namespace, configuring `networking.gke.io/certmap` (or a cert-manager `Certificate` / ExternalSecret resource), or adding a scoped `ReferenceGrant` in the target Secret's namespace.

### B. Missing `ReferenceGrant` (Cross-Namespace `HTTPRoute` or `Gateway`)

- Inspect every `HTTPRoute` `backendRefs` entry whose `namespace` is set and differs from `HTTPRoute.metadata.namespace`, and every `Gateway` `certificateRefs` entry whose `namespace` differs from `Gateway.metadata.namespace`.
- Check `HTTPRoute.status.parents[].conditions` for `ResolvedRefs: False` with reason `RefNotPermitted` (and `Gateway.status.listeners[].conditions` for the same).
- **Critical placement rule**: The `ReferenceGrant` MUST be created in the **target** namespace (the namespace owning the backend `Service` or TLS `Secret`), NOT the namespace of the `HTTPRoute` or `Gateway`.
- **Remediation**: Draft a minimal scoped `ReferenceGrant` PR in the target namespace (prefer setting `to[].name` instead of granting access to every object of that kind in the namespace):
  ```yaml
  apiVersion: gateway.networking.k8s.io/v1beta1
  kind: ReferenceGrant
  metadata:
    name: allow-<source-ns>-httproute
    namespace: <target-ns>
  spec:
    from:
      - group: gateway.networking.k8s.io
        kind: HTTPRoute
        namespace: <source-ns>
    to:
      - group: ""
        kind: Service
        name: <target-service>
  ```
  (Note: core `Service` uses empty string `group: ""`.)
- Also check `parentRefs` attachment: if `HTTPRoute` lives in a different namespace than its `Gateway`, verify the `Gateway` listener sets `allowedRoutes.namespaces.from: Selector` (with matching label) or `All` rather than `Same` (`Accepted: False`, reason `NotAllowedByListeners`).

### C. `BackendConfig`, `GCPBackendPolicy`, and `HealthCheckPolicy` Issues

- **Ingress vs Gateway API mismatch**: `BackendConfig` (`cloud.google.com/v1`) applies to GKE Ingress only. GKE Gateway API ignores `cloud.google.com/backend-config` annotations; Gateway workloads require `GCPBackendPolicy` and `HealthCheckPolicy` (`networking.gke.io/v1`). Flag when a Gateway-backed `Service` relies solely on a `BackendConfig` for health checks, timeouts, or Cloud Armor.
- **Broken or unattached policy**: Inspect `status.ancestors[].conditions` (`Accepted: False`, `TargetNotFound`, `Conflicted`) and `spec.targetRef` (`group: ""`, `kind: Service`, exact `name`).
- **Probe mismatch**: Verify `HealthCheckPolicy` / `BackendConfig` health-check `port` (or `portSpecification`), protocol (`HTTP` vs `HTTPS` vs `GRPC`), and `requestPath` match the container's serving port and readiness endpoint. Note that NEG backends require container-level target port routing, not mismatched `NodePort` probes.

### D. Shadowed Health-Check Firewalls

- Google Cloud load balancer health-check probes originate from `130.211.0.0/22` and `35.191.0.0/16` (and `209.85.152.0/22`, `209.85.204.0/22` for legacy HTTP/HTTPS/SSL/TCP proxy load balancers where applicable).
- Run:
  ```bash
  gcloud compute firewall-rules list --project=<project> \
    --filter="network~<vpc-name>" \
    --format="table(name,network,direction,priority,sourceRanges.list(),targetTags.list(),targetServiceAccounts.list(),allowed[].map().firewall_rule().list(),denied[].map().firewall_rule().list(),disabled)"
  ```
- Flag:
  1. No enabled `INGRESS` `ALLOW` rule covering `35.191.0.0/16` and `130.211.0.0/22` for the cluster node tags/service accounts and backend container ports (while backends show `UNHEALTHY` or `Unknown`).
  2. A higher-priority (lower numeric `priority` value) enabled `INGRESS` `DENY` rule (such as priority `900` denying `0.0.0.0/0` above a priority `1000` health-check allow rule) shadowing the allow rule.
- **Remediation**: Propose a Terraform / Config Connector PR raising the health-check allow rule's priority (lower number) above the deny rule, scoped tightly to the Google Cloud probe ranges, cluster node target tags/service accounts, and required serving ports.

### E. Regional vs Global Scope Mismatch

- Compare `Gateway.spec.gatewayClassName` scope against referenced GCP resources:
  - Global classes (for example `gke-l7-global-external-managed`, `gke-l7-gxlb`): require global static IP addresses (`NamedAddress`), global SSL policies, and global/classic Certificate Manager maps/certificates.
  - Regional classes (for example `gke-l7-regional-external-managed`, `gke-l7-rilb`): require regional static IP addresses in the **same region** as the cluster, regional SSL policies, regional Certificate Manager resources (or in-cluster TLS Secret), and a `REGIONAL_MANAGED_PROXY` proxy-only subnet in the VPC and region.
- Flag mismatches in `Gateway.status.conditions`, events (`SyncLoadBalancerFailed`), or workspace Terraform/manifest definitions, and propose a repo-native PR aligning the resource scope or adding the missing proxy-only subnet.
