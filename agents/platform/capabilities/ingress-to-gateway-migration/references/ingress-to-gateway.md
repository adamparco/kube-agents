# Ingress to Gateway API Migration Reference

Translate `ingress-nginx` (EOL) and GCE `Ingress` stacks into dual-run GKE Gateway API manifests (`gateway.networking.k8s.io/v1` and `networking.gke.io/v1`). Leave every legacy `Ingress`, `BackendConfig`, `FrontendConfig`, and `ManagedCertificate` untouched in phase 1.

When a source `Ingress` depends on `unsupported` directives such as `configuration-snippet`, `server-snippet`, or embedded Lua (especially auth/access checks), do NOT emit a partial GKE `Gateway`/`HTTPRoute` that silently drops that logic; keep the legacy `Ingress` untouched, write no misleading GKE Gateway manifest, and present the classification table plus a verified migration option. Consider Envoy Gateway or Service Extensions only for features they support. Always cite the exact source annotation key verbatim (for example, `nginx.ingress.kubernetes.io/configuration-snippet`, `nginx.ingress.kubernetes.io/server-snippet`) in the classification table alongside any inner directives. For supported dual-run migrations, group related manifests cleanly into compact multi-document YAML files matching repository style (for example, `gateway.yaml` with `Gateway` + `GCPGatewayPolicy`, `httproute.yaml` with `HTTPRoute`(s) + `ReferenceGrant`, and `policies.yaml` with `GCPBackendPolicy` + `HealthCheckPolicy`).

## 1. Core Resource Mapping

First identify the serving frontend. A `LoadBalancer` Service alone is an L4 endpoint, not evidence of Ingress, DNS ownership or TLS. Confirm the application speaks HTTP(S), which clients must reach it, hostname and TLS requirements. Keep the original Service and address live. Trial a distinct frontend and IP; use a separate backend Service if needed. Trace `HTTPRoute.backendRefs.port` to the **Service port**, resolve any named `targetPort` through EndpointSlices to the serving Pod port, and verify the application actually listens there.

For an internal Service, preserve regional versus cross-region access. Consider `gke-l7-rilb` with a regional internal address and active proxy-only subnet in the same region and VPC. Don't default to a public class or expand access. Gateway API enablement and class acceptance alone don't prove the path works.

| Source Object                                     | Target Object (`apiVersion`)                                                               | Notes                                                                                                                                                                                                   |
| ------------------------------------------------- | ------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Ingress` (`networking.k8s.io/v1`)                | `Gateway` + `HTTPRoute` (`gateway.networking.k8s.io/v1`)                                   | Split listener/IP/TLS into `Gateway` and host/path routing into `HTTPRoute`.                                                                                                                            |
| `BackendConfig` (`cloud.google.com/v1`)           | `GCPBackendPolicy` (`networking.gke.io/v1`) + `HealthCheckPolicy` (`networking.gke.io/v1`) | `healthCheck` splits into `HealthCheckPolicy`; timeout, Cloud Armor, IAP, CDN, logging, session affinity, and connection draining move to `GCPBackendPolicy`.                                           |
| `FrontendConfig` (`networking.gke.io/v1beta1`)    | `GCPGatewayPolicy` (`networking.gke.io/v1`) + redirect `HTTPRoute`                         | `sslPolicy` and `allowGlobalAccess` move to `GCPGatewayPolicy`. `redirectToHttps` becomes a separate `HTTPRoute` on the HTTP listener with a `RequestRedirect` filter (`statusCode: 301`).              |
| `ManagedCertificate` (`networking.gke.io/v1`)     | New Certificate Manager `CertificateMap` on a supporting `GatewayClass`                    | `Gateway` cannot reference the Ingress `ManagedCertificate`. Mark `manual-review`. For the global handover use the managed path in section 3; a TLS `Secret` is not an attachment for that certificate. |
| Cross-namespace backend `Service` or TLS `Secret` | `ReferenceGrant` (`gateway.networking.k8s.io/v1beta1`)                                     | Place in the target namespace (the namespace owning the `Service` or `Secret`).                                                                                                                         |

## 2. `ingress-nginx` Annotation Mapping

| Annotation / Feature                                                                                                     | Bucket                                                            | Target or Alternative                                                                                                                                                                                                                                                      |
| ------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ssl-redirect`, `force-ssl-redirect`                                                                                     | `auto-translatable`                                               | Separate `HTTPRoute` attached to HTTP (`80`) listener with `RequestRedirect` (`scheme: https`, `statusCode: 301`).                                                                                                                                                         |
| `proxy-read-timeout`, `proxy-send-timeout`, `proxy-connect-timeout`                                                      | `auto-translatable`                                               | `GCPBackendPolicy` `spec.default.timeoutSec` (integer seconds; note connect timeout is not independently tunable on GKE L7 LB).                                                                                                                                            |
| `enable-cors`, `cors-allow-origin`, `cors-allow-methods`, `cors-allow-headers`, `cors-allow-credentials`, `cors-max-age` | `manual-review` (or `auto-translatable` for simple static origin) | Emit `HTTPRoute` `ResponseHeaderModifier` for simple static headers or Gateway API `CORS` filter if the cluster CRD supports it; flag dynamic multi-origin matching and `OPTIONS` preflight handling explicitly (verify CRD version, handle in app, or use Envoy Gateway). |
| `rewrite-target` (static prefix, no regex or case change)                                                                | `auto-translatable`                                               | `HTTPRoute` `URLRewrite` filter (`ReplacePrefixMatch` or `ReplaceFullPath`).                                                                                                                                                                                               |
| `rewrite-target` with regex capture groups (`$1`, `$2`) or `use-regex` PCRE lookaheads                                   | `unsupported`                                                     | Standard `URLRewrite` cannot substitute captured groups. Verify both matching and substitution support; see the parity checks below.                                                                                                                                       |
| `affinity: cookie`, `session-cookie-max-age`                                                                             | `auto-translatable`                                               | `GCPBackendPolicy` `spec.default.sessionAffinity` (`type: GENERATED_COOKIE`, `cookieTtlSec`).                                                                                                                                                                              |
| `backend-protocol: HTTPS` or `GRPC`                                                                                      | `auto-translatable`                                               | Set `Service` `spec.ports[].appProtocol` (`HTTPS` or `HTTP2` / `kubernetes.io/h2c`).                                                                                                                                                                                       |
| `canary` + `canary-weight` / `canary-by-header`                                                                          | `auto-translatable`                                               | `HTTPRoute` `backendRefs[].weight` or `matches[].headers`.                                                                                                                                                                                                                 |
| `whitelist-source-range`                                                                                                 | `manual-review`                                                   | Cloud Armor security policy attached via `GCPBackendPolicy` `spec.default.securityPolicy` (create policy out of band).                                                                                                                                                     |
| `limit-rps`, `limit-rpm`, `limit-connections`                                                                            | `manual-review`                                                   | Cloud Armor rate-limiting rule (attached via `GCPBackendPolicy`), or **Envoy Gateway** `BackendTrafficPolicy` `rateLimit`.                                                                                                                                                 |
| `custom-headers`, `proxy-set-header`                                                                                     | `auto-translatable`                                               | `HTTPRoute` `RequestHeaderModifier` / `ResponseHeaderModifier` (or `GCPBackendPolicy` `customRequestHeaders`).                                                                                                                                                             |
| `proxy-body-size`                                                                                                        | `manual-review`                                                   | No NGINX-style per-route body cap on GKE L7 LB; enforce in application, Cloud Armor, or **Envoy Gateway**.                                                                                                                                                                 |
| `cert-manager.io/cluster-issuer`                                                                                         | `manual-review`                                                   | Keep with cert-manager Gateway API integration enabled, or switch to Certificate Manager `CertificateMap`.                                                                                                                                                                 |
| `configuration-snippet`, `server-snippet`, `stream-snippet`                                                              | `unsupported`                                                     | Arbitrary NGINX config has no GKE Gateway API equivalent. **Never silently drop.** Recommend **Envoy Gateway** (native filters or `EnvoyPatchPolicy`), Cloud Service Extensions, or moving logic into the application.                                                     |
| `lua-resty-*`, `auth-snippet`, embedded Lua (`access_by_lua*`, `content_by_lua*`)                                        | `unsupported`                                                     | No Lua runtime in GKE Gateway API. **Never silently drop.** Recommend **Envoy Gateway** (`EnvoyExtensionPolicy`, Lua/Wasm, or `ext_proc`) or GKE Service Extensions callouts.                                                                                              |
| `auth-url`, `auth-signin`, `auth-response-headers`                                                                       | `unsupported`                                                     | Recommend IAP (`GCPBackendPolicy` `spec.default.iap`) for Google/GCIP identity, or **Envoy Gateway** `SecurityPolicy` `extAuth`.                                                                                                                                           |

### Check rewrite parity before proposing a replacement

`ingress-nginx` with `use-regex: "true"` matches paths case-insensitively. Gateway `PathPrefix` matches case-sensitive path segments. A `ReplacePrefixMatch` filter applies **after** matching and cannot fix a missed route. For example, a prefix of `/api` can match `/api/item` but misses `/API/item` and `/Api/item` even when the original regex matches all three.

Preserve the backend Service and port. Compare the intended backend and rewritten path on both frontends for the actual prefix, lowercase, uppercase and mixed-case requests, with and without a trailing slash and suffix. Include a near-miss outside the segment boundary. Do not claim equivalence from one successful response. Neither regex matching nor choosing another controller such as Envoy Gateway guarantees arbitrary PCRE or capture substitution. Verify the exact pattern and rewrite against the implementation and version. If unsupported, keep the legacy path and recommend a tested application-level rewrite with routing that delivers all intended variants without expanding access.

## 3. GKE `GatewayClass` Selection and Scope Trap

| `GatewayClass`                     | Scope                    | Required Matching Resources                                                                                                                                                                    |
| ---------------------------------- | ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `gke-l7-global-external-managed`   | Global external          | Global static IP, global Cloud Armor policy, global SSL policy, global Certificate Manager `CertificateMap` (or an independent same-namespace TLS `Secret`).                                   |
| `gke-l7-regional-external-managed` | Regional external        | Regional static IP (same region as cluster), regional Cloud Armor policy, regional SSL policy, regional Certificate Manager cert or independent TLS `Secret`, regional **proxy-only subnet**.  |
| `gke-l7-rilb`                      | Regional internal        | Regional internal static IP, regional SSL/Cloud Armor policy, regional **proxy-only subnet**. Use `allowGlobalAccess: true` in `GCPGatewayPolicy` only for approved cross-region reachability. |
| `gke-l7-gxlb`                      | Global external (legacy) | Prefer `gke-l7-global-external-managed` for new migrations unless constrained by an existing feature.                                                                                          |

**Regional vs global mismatch trap:** Always check `gatewayClassName` against every referenced IP address (`global-static-ip-name` vs `regional-static-ip-name`), Cloud Armor policy, SSL policy, certificate map, and `Ingress` class (`gce` vs `gce-internal`). Flag any cross-scope pairing as a blocker before provisioning, and explain which resource must be aligned (global with global, regional with regional).

### TLS handover for a global external Gateway

- **Google-managed path:** keep the legacy `Ingress` and `ManagedCertificate`. With a map-capable class such as `gke-l7-global-external-managed`, pre-provision a separate Google-managed Certificate Manager certificate using DNS authorization while traffic still points at Ingress. Map the hostname to the certificate in a `CertificateMap` and attach the map with `networking.gke.io/certmap`. Do not assume a regional class supports this global map.
- **Independent alternative:** Google-managed private keys are non-exportable. A listener using `tls.certificateRefs` needs a separate, independently provisioned compatible certificate and matching private key managed in a Kubernetes TLS `Secret`. Verify class support and use this **instead of** the map, not alongside it. Never request, read or emit Secret contents or private keys.

## 4. Silent Traps Checklist

- **Missing or cross-namespace TLS `Secret`:** Verify every `certificateRefs` entry exists in the `Gateway` namespace (or add a `ReferenceGrant` in the `Secret` namespace). Never read or emit `Secret.data`. If the `Secret` is absent from the repo or unverified on the cluster, flag it with `# TODO(human):`.
- **Probe and proxy reachability:** A default-deny `NetworkPolicy` alone shows risk, not a failed probe. Evaluate the union of all ingress allows selecting the backend Pods, enforcement and effective VPC firewall rules including higher-level policies. Trace health checks (`35.191.0.0/16`, `130.211.0.0/22`) separately from application traffic (regional proxies use the proxy-only subnet). Check the actual source, protocol and destination port for each. State what remains unverified if rules or backend health are unavailable.
- **Cross-namespace `HTTPRoute` backends:** A route in namespace `A` referencing a `Service` in namespace `B` requires `ReferenceGrant` in namespace `B`.
- **Cross-namespace `HTTPRoute` parent attachment:** If `HTTPRoute` lives in a different namespace than `Gateway`, set `spec.listeners[].allowedRoutes.namespaces.from: Selector` (with `matchLabels`) or `All` on the `Gateway`.
- **Probe configuration:** GKE Gateway doesn't infer health checks from kubelet readiness. Without a `HealthCheckPolicy`, check the generated defaults rather than assuming failure. For HTTP, verify `/` returns `200` on the serving port. If the application needs a different path, port or protocol, specify it in a `HealthCheckPolicy` targeting the backend Service. Verify NEG endpoints and load-balancer health separately.
- **Static IP collision:** Never reuse the active `Ingress` or Service IP for the trial. Reserve a new static IP for `Gateway`; validate it per section 6 before shifting DNS.
- **Backend timeout and CORS:** Ensure `GCPBackendPolicy` `targetRef` points to the `Service` in the same namespace (`group: ""`, `kind: Service`). Note that `GCPBackendPolicy` cannot target a `Service` in another namespace.

## 5. Minimal YAML Skeletons

### Gateway and `GCPGatewayPolicy`

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: app-gateway
  namespace: default
  annotations:
    # TODO(human): map the hostname to the DNS-authorized Google-managed certificate.
    networking.gke.io/certmap: TODO_HUMAN_CERT_MAP
spec:
  gatewayClassName: gke-l7-global-external-managed
  addresses:
    - type: NamedAddress
      value: TODO_HUMAN_NEW_STATIC_IP # Must match GatewayClass scope (global vs regional).
  listeners:
    - name: http
      protocol: HTTP
      port: 80
      allowedRoutes:
        namespaces:
          from: Same
    - name: https
      protocol: HTTPS
      port: 443
      allowedRoutes:
        namespaces:
          from: Same
      # Independent certificate only: remove the certmap annotation before using a TLS Secret.
      # tls:
      #   mode: Terminate
      #   certificateRefs:
      #     - kind: Secret
      #       name: app-tls
---
apiVersion: networking.gke.io/v1
kind: GCPGatewayPolicy
metadata:
  name: app-gateway-policy
  namespace: default
spec:
  default:
    sslPolicy: TODO_HUMAN_SSL_POLICY
  targetRef:
    group: gateway.networking.k8s.io
    kind: Gateway
    name: app-gateway
```

### `HTTPRoute` (Traffic + HTTP-to-HTTPS Redirect) and `ReferenceGrant`

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: app-route
  namespace: default
spec:
  parentRefs:
    - name: app-gateway
      sectionName: https
  hostnames:
    - app.example.com
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /api
      backendRefs:
        - name: app-svc
          port: 80
---
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: app-https-redirect
  namespace: default
spec:
  parentRefs:
    - name: app-gateway
      sectionName: http
  hostnames:
    - app.example.com
  rules:
    - filters:
        - type: RequestRedirect
          requestRedirect:
            scheme: https
            statusCode: 301
---
# Place in the TARGET namespace (backend-ns) whenever an HTTPRoute in default references a Service in backend-ns.
apiVersion: gateway.networking.k8s.io/v1beta1
kind: ReferenceGrant
metadata:
  name: allow-default-httproute-to-backend
  namespace: backend-ns
spec:
  from:
    - group: gateway.networking.k8s.io
      kind: HTTPRoute
      namespace: default
  to:
    - group: ""
      kind: Service
      name: backend-svc
```

### `GCPBackendPolicy` and `HealthCheckPolicy`

```yaml
apiVersion: networking.gke.io/v1
kind: GCPBackendPolicy
metadata:
  name: app-backend-policy
  namespace: default
spec:
  default:
    timeoutSec: 60
    securityPolicy: TODO_HUMAN_CLOUD_ARMOR_POLICY
    connectionDraining:
      drainingTimeoutSec: 30
    logging:
      enabled: true
      sampleRate: 1000000
  targetRef:
    group: ""
    kind: Service
    name: app-svc
---
apiVersion: networking.gke.io/v1
kind: HealthCheckPolicy
metadata:
  name: app-health-check
  namespace: default
spec:
  default:
    checkIntervalSec: 10
    timeoutSec: 5
    healthyThreshold: 2
    unhealthyThreshold: 3
    logConfig:
      enabled: true
    config:
      type: HTTP
      httpHealthCheck:
        portSpecification: USE_FIXED_PORT
        port: 8080
        requestPath: /healthz
  targetRef:
    group: ""
    kind: Service
    name: app-svc
```

## 6. Staged Cutover, Verification, and Rollback Checklist

1. **Pre-cutover:** Reserve a new static IP (matching `GatewayClass` scope), verify the class and certificate attachment chosen in section 3, create matching-scope Cloud Armor and SSL policies, verify proxy-only subnet (if regional/internal), verify firewall and `NetworkPolicy` allow `35.191.0.0/16` and `130.211.0.0/22`, and lower DNS TTL (for example, 60s) at least one prior TTL before cutover.
2. **Phase 1 merge (dual-run):** Merge the PR adding Gateway API objects while leaving legacy `Ingress`, `BackendConfig`, `FrontendConfig`, and `ManagedCertificate` intact.
3. **Verify the new path before shifting DNS.** Include these operator checks even in a concise migration review; do not report success from the diff, an existing Service or the old Ingress status.
   - `kubectl --context <ctx> -n <gateway-ns> get gateway/<gateway> -o yaml`: confirm `Programmed=True`, the intended listener and the new address. Check `kubectl --context <ctx> -n <route-ns> get httproute/<route> -o yaml` for `Accepted=True` and `ResolvedRefs=True` on that Gateway parent, not a different attachment. Check that status reflects the current generation.
   - Check attachment of any `GCPBackendPolicy`, `GCPGatewayPolicy` and `HealthCheckPolicy` and confirm Cloud Load Balancing reports healthy backends.
   - For HTTPS with a map, check the new Certificate Manager certificate is `ACTIVE` and the hostname maps to it. For an independent TLS certificate, verify the listener reference and the certificate served on the new endpoint. An active legacy `ManagedCertificate` is not evidence for Gateway. Replace placeholder domains with a real controlled hostname before validation.
   - Give the operator a route-specific probe, for example `curl -sS -i --resolve "${HOST}:443:${GATEWAY_IP}" "https://${HOST}/shop"`. Use the real hostname for SNI and Host, the new Gateway address, and the actual path. Require a trusted chain, hostname match and expected application status and content, including any rewrite. Do not disable TLS verification. Test redirects only where configured. Hold DNS on a missing or failed check.
4. **Staged DNS cutover:** Shift weighted DNS records in steps (for example, 5% -> 25% -> 50% -> 100%), monitoring 4xx/5xx rate, p95/p99 latency, TLS handshake errors, and backend health at each step.
5. **Rollback:** Before cutover, stop the trial without disturbing the old path. After a shift, recheck the original address, TLS, route and backend health. Restore DNS or client traffic to the healthy original endpoint first. Keep both paths serving through cache expiry and connection drain. Confirm client recovery and no remaining trial traffic before reverting or pruning Gateway resources. A manifest revert alone doesn't redirect callers.
6. **Phase 2 cleanup (separate PR after soak):** Once traffic sits at 100% on `Gateway` for the agreed soak window, open a separate PR removing the legacy `Ingress`, `BackendConfig`, `FrontendConfig`, `ManagedCertificate`, and unused static IP.
