# Connectivity, Firewall, and Service Mesh Triage

Use this guide with `connectivity-and-mesh-triage` to trace dropped traffic, 502/503/504 errors, unhealthy load-balancer backends, or DNS/mesh routing failures from edge to pod.

Report a compact 7-hop table (`Hop | Layer | Verdict | Finding | Receipt`) following the exact 1-7 order below (one short line per hop; use strictly `PASS`, `FAIL`, or `UNVERIFIED`) and name the exact blocking object, rule, or port. In the Verdict bullet, immediately note the ruled-out healthy layers (such as `Running`/`Ready` backend pods and ready `EndpointSlice` entries) alongside the failing hop. Never read or print `Secret` data or TLS private keys.

## 1. Gateway / Ingress, TLS References, and Route Attachment

Check `Gateway`, `HTTPRoute`, `Ingress`, `Service`, and `EndpointSlice` status conditions before inspecting application logs:

```bash
kubectl get gateway/<gw> -n <ns> -o json
kubectl get httproute -n <ns> -o custom-columns=NAME:.metadata.name,HOSTNAMES:.spec.hostnames
kubectl get events -n <ns> --sort-by=.lastTimestamp -o custom-columns=LAST:.lastTimestamp,TYPE:.type,REASON:.reason,OBJ:.involvedObject.name,MSG:.message
kubectl get svc/<svc> -n <ns> -o json
kubectl get endpointslices -n <ns> -l kubernetes.io/service-name=<svc> -o json
```

Look for:

- **Gateway silent deadlock on missing TLS `Secret`**:
  - `Gateway` reports `Accepted=True` (or `False`) with `Programmed=False`, and the HTTPS listener reports `ResolvedRefs=False` (`reason: InvalidCertificateRef`, `Secret not found`, or `RefNotPermitted` when crossing namespaces without a `ReferenceGrant`).
  - Meanwhile, backend pods are `Running`/`Ready` and `EndpointSlice` entries are healthy (`conditions.ready: true`), so pod-level monitoring looks green while the load balancer is never programmed or keeps serving stale config.
  - Explicitly rule out backend pods and `EndpointSlice` health by citing their ready status, and pinpoint the exact missing `certificateRefs` `Secret` name (or missing `ReferenceGrant`) **without** reading `Secret` contents.
  - Propose restoring/provisioning the TLS `Secret` via the team's secret manager (for example, `ExternalSecret` or `cert-manager` `Certificate` or Certificate Manager `certificateMap`) or fixing the typo/namespace/`ReferenceGrant` in a GitOps PR.
- **Unaccepted `GatewayClass` or `HTTPRoute`**: check `HTTPRoute.status.parents[].conditions` (`Accepted`, `ResolvedRefs`, `NoMatchingListenerHostname`, `NoMatchingParent`, `BackendNotFound`).
- **Named `targetPort` mismatch**: `Service.spec.ports[].targetPort` names a port that no container declares in `spec.containers[].ports[].name`, leaving `EndpointSlice.ports` missing that port even though pod IPs appear under other ports.

## 2. Load Balancer, BackendService, and NEG

Check GKE NEG registration and backend health:

- `kubectl get svcneg -n <ns> -o custom-columns=NAME:.metadata.name,ZONES:.status.networkEndpointGroups[*].zone,STATE:.status.networkEndpointGroups[*].state`
- Confirm `Service` carries `cloud.google.com/neg: '{"ingress": true}'` (or exposed/standalone NEG) when using container-native load balancing.
- Check `HealthCheckPolicy` / `GCPBackendPolicy` / `BackendConfig` port, protocol, and request path against the actual container listening port and readiness endpoint.
- For regional external/internal Application Load Balancers (`gke-l7-rilb`, `gke-l7-regional-external-managed`), confirm a `REGIONAL_MANAGED_PROXY` proxy-only subnet exists in the VPC and region with free IPs, and allowlist ingress from that proxy-only CIDR.
- If `gcloud compute backend-services get-health` is not available in the read-only tool allowlist, hand the exact command to the operator.

## 3. Health-Check Firewall Priority Evaluation

Google Cloud Load Balancer health checks probe backends from these documented Google Cloud ranges:

- **Application / Proxy / GFE health checks (and modern GKE NEG health checks)**: `35.191.0.0/16` and `130.211.0.0/22`
- **Legacy Network Load Balancer (pass-through) health checks**: `209.85.152.0/22`, `209.85.204.0/22`, and `35.191.0.0/16`

Inspect rules with:

```bash
gcloud compute firewall-rules list --project=<project> --filter='network~<vpc>' --format=json
```

Evaluate **every** applicable rule (including **hierarchical firewall policies** and **global/regional network firewall policies**, which evaluate before VPC firewall rules unless they emit `goto_next`):

1. Filter to `disabled != true` and `direction == "INGRESS"`.
2. Match target scope: `targetTags` containing the cluster's node tag (`gke-<cluster>-<hash>-node`), `targetServiceAccounts` matching the node SA, or empty (applies to all instances in the VPC).
3. Match `sourceRanges` that equal or contain `35.191.0.0/16` or `130.211.0.0/22` (including supernets such as `0.0.0.0/0` or `35.0.0.0/8`).
4. Match protocol/port (TCP `<containerPort>` or `<nodePort>`, or `all`).
5. Sort by **`priority` ascending** (lower integer wins; at **equal** priority, **`DENY` beats `ALLOW`**).

**Shadowed `ALLOW` pattern**: a lower-priority-number `DENY` rule (for example, priority `500` or `900`) matching `35.191.0.0/16`, `130.211.0.0/22`, or `0.0.0.0/0` silently drops health-check probes even when `k8s-fw-*` or `allow-health-checks` exists at priority `1000` (or `1000` `DENY` beats `1000` `ALLOW`). Name:

- The exact blocking `DENY` rule (name, priority, `sourceRanges`, `targetTags`, `denied` ports).
- The exact shadowed `ALLOW` rule (name, priority).
- The exact fix (raise the `ALLOW` rule's precedence to a numerically lower priority than the `DENY` rule, scoped strictly to `35.191.0.0/16` and `130.211.0.0/22`, the node tag, and the required port, or narrow the `DENY` rule, via Terraform/KCC/firewall policy PR).

## 4. Dataplane V2 (`anetd`) and Orphaned `CiliumEndpoint`

Check on Dataplane V2 clusters:

```bash
kubectl get pods -n kube-system -l k8s-app=cilium -o wide
kubectl get pods -n kube-system -o custom-columns=NAME:.metadata.name,READY:.status.containerStatuses[*].ready,RESTARTS:.status.containerStatuses[*].restartCount,NODE:.spec.nodeName | grep anetd
kubectl get ciliumendpoints -n <ns> -o custom-columns=NAME:.metadata.name,ENDPOINT:.status.id,IP:.status.networking.addressing[0].ipv4,IDENTITY:.status.identity.id,STATE:.status.state
```

(Or query across namespaces with `agentic.fleet_query k8s --resource ciliumendpoints --group cilium.io --version v2 --contexts <ctx>`.)

Look for:

- `anetd` restarting, `CrashLoopBackOff`, or `OOMKilled` on the affected node.
- **Orphaned or duplicate-IP `CiliumEndpoint` (`CEP`)**: a `CiliumEndpoint` whose `ownerReferences` or name points to a deleted pod while its IPv4 matches a newly scheduled pod, causing policy drops or stale eBPF identity mapping.
- `NetworkPolicy` or `CiliumNetworkPolicy` denying ingress from health-checkers, the proxy-only subnet, or caller pods, or denying egress.

## 5. Private Service Connect (PSC) and Egress Deny-All

On private / PSC-enabled GKE clusters, inspect egress `NetworkPolicy` objects and VPC `EGRESS` firewall rules:

- Confirm TCP **`443`** is allowed to the control plane / PSC endpoint, Google APIs (`restricted.googleapis.com` / `private.googleapis.com`), `sts.googleapis.com` (WIF), and Artifact Registry.
- Confirm TCP **`10250`** is allowed between control plane and nodes (kubelet metrics, logs, exec, port-forward) and webhook ports (such as `8443` or `9443`) are allowed for admission/conversion webhooks.
- Confirm TCP **`80`** to `169.254.169.254/32` (DPv2) or TCP **`988`** to `169.254.169.252/32` (legacy) is allowed for `gke-metadata-server`.
- Confirm TCP/UDP **`53`** to `kube-dns` / `node-local-dns` (`169.254.20.10`) is not blocked by a default-deny egress `NetworkPolicy`.
- For outbound internet traffic from private nodes, verify Cloud NAT router existence (`gcloud compute routers list`), IP allocation, and `PORT_ALLOCATION_FAILURE` / `OUT_OF_RESOURCES` logs.

## 6. DNS and `conntrack`

- Check `kube-dns` and `node-local-dns` pods in `kube-system` (`kubectl get pods -n kube-system -o wide`) and recent errors.
- Check for `ndots: 5` search-path amplification (external names without a trailing dot trigger 4-5 redundant A/AAAA lookups), causing UDP socket pressure and `nf_conntrack` table exhaustion (`nf_conntrack: table full, dropping packet` on the node).
- Verify TCP 53 is permitted when UDP responses exceed 512 bytes and fall back to TCP.

## 7. Cloud Service Mesh (ASM) `ServiceEntry` Collision

Query `ServiceEntry` objects via `agentic.fleet_query k8s` (bounded, paginated) across both `networking.istio.io/v1` and `v1beta1`:

```bash
python3 -m agentic.fleet_query k8s \
  --resource serviceentries --group networking.istio.io --version v1 \
  --contexts <ctx> \
  --fields 'ns=metadata.namespace,name=metadata.name,hosts=spec.hosts,exportTo=spec.exportTo,resolution=spec.resolution,addresses=spec.addresses'
```

Look for:

- Two or more `ServiceEntry` objects in different namespaces declaring overlapping or identical `spec.hosts` (including wildcards like `*.example.com`) where `spec.exportTo` is omitted or contains `"*"` (omitted `exportTo` defaults to exporting to **all** namespaces in the mesh).
- VIP / `spec.addresses` collisions or mismatched `spec.resolution` (`DNS` vs `STATIC` vs `NONE`) and `spec.location` (`MESH_EXTERNAL` vs `MESH_INTERNAL`).
- **Remediation**: do not delete another team's `ServiceEntry` unilaterally. Identify both owning namespaces/teams (via labels/`CODEOWNERS`), and recommend scoping non-shared entries with `exportTo: ["."]` (or explicit consumer namespaces) via PR, plus reconciling which single team owns any shared host.
