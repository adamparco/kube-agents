# IaC PR Risk Gate

Run this gate on human and coding-agent pull requests touching Helm, Kustomize, plain YAML, Terraform/OpenTofu, or Config Connector (KCC). Evaluate **every** check and report **every** defect; never stop after the first failure.

## 1. Required Commands

Run both `preflight` and `render` in parallel against the PR git range (pass explicit `--base` and `--head`, for example `main` and `HEAD`; omitting `--base` uses `HEAD~1`, omitting `--head` reads the working tree). If `changed_files` is empty for `main`..`HEAD`, retry once with `--base HEAD~1 --head HEAD`. Do not run `--help`, do not pass `--contract /dev/stdin`, and do not run `agentic.capabilities describe` or redundant `check` calls once `preflight` and `render` provide the full diff and verdict.

```bash
# 1. Run default preflight (renders + evaluates 4 universal invariants + grades risk)
python3 -m agentic.verify preflight --repo <dir> --base <base> --head <head> --format json

# 2. Inspect rendered objects, Terraform/KCC attribute changes, errors, and diff
python3 -m agentic.verify render --repo <dir> --base <base> --head <head>
```

When running `agentic.verify check` against a contract that sets `require_receipts: true` (including this pack's `capability.yaml`), pass a JSON receipts array via `--receipts <receipts-path>` (or pass `{"receipts": [...]}` via `--context-json` on `preflight`, which has no `--receipts` flag):

```bash
python3 -m agentic.verify check --contract <contract-path> \
  --repo <dir> --base <base> --head <head> --receipts <receipts-path>
```

If Helm hooks fail offline rendering, retry with `--no-hooks` and note that hooks were excluded.

Note: `agentic.verify` upgrades `low` risk to `medium` when changed paths contain `prod/` or `production/`, and classifies `ConfigMap` key modifications as `medium` (`CONFIGMAP_KEY_MODIFIED`). Keep the **gate verdict** separate from `preflight`'s `risk.level`: set the gate verdict to `FAIL (BLOCK)` if any check fails (including `autopilot_ratio` or missing requests), `UNKNOWN` if none fail and any check is `UNKNOWN`, or `PASS` only when zero fail and zero are `UNKNOWN`; for **Risk grade** and **Auto-merge eligible**, always echo `preflight`'s exact `risk.level` and `automerge_eligible` boolean (do not replace `high` with `unknown`, do not downgrade `medium` to `low`, and do not claim auto-merge is eligible when `automerge_eligible` is `false`).

## 2. Gate Checks (Check All, Never Short-Circuit)

| Check                                   | Invariant / Source                                   | Fail / Block Condition                                                                                                                                                                                                                                                                                                                                                                              | When N/A or Unknown                                                                                                                                                                                                                                                                                                                                       |
| --------------------------------------- | ---------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Inline credentials & Secrets            | `no_secret_values` + diff/render inspection          | `kind: Secret` with populated `data` or `stringData`; high-confidence token patterns (PEM private key, GitHub/AWS/GCP/Slack token, JWT); or hardcoded plaintext credential literals in `ConfigMap`, `env[].value`, Helm values, or `.tf` files (for example `PASSWORD`, `API_KEY`, `SECRET_KEY`, `TOKEN` literals instead of `secretKeyRef`, External Secrets, or Secret Manager).                  | **Never echo the secret value.** Print only `<REDACTED>`, file path, object, key name, or pattern label.                                                                                                                                                                                                                                                  |
| Privileged containers & host namespaces | `no_privileged`                                      | `securityContext.privileged: true`, `hostNetwork: true`, `hostPID: true`, or `hostIPC: true` in any container, initContainer, or ephemeralContainer. Also note warnings for `allowPrivilegeEscalation: true`, `runAsUser: 0`, or dangerous capabilities (`ALL`, `SYS_ADMIN`, `NET_ADMIN`, `SYS_PTRACE`, `DAC_OVERRIDE`).                                                                            | N/A when no pod-bearing objects exist (`no_privileged` reports `pass` with 0 checked).                                                                                                                                                                                                                                                                    |
| Fail-closed webhook exclusions          | `system_namespaces_excluded`                         | `ValidatingWebhookConfiguration` or `MutatingWebhookConfiguration` with `failurePolicy: Fail` (or omitted, since `Fail` is default) whose `namespaceSelector` does not exclude `kube-system` (`kubernetes.io/metadata.name NotIn [kube-system]` or `In` list omitting it). Recommend also excluding `gke-system`, `config-management-system`, `kube-public`, and `kube-node-lease` when applicable. | N/A when no fail-closed admission webhooks exist.                                                                                                                                                                                                                                                                                                         |
| PodDisruptionBudget eviction allowance  | `pdb_allows_disruption`                              | `maxUnavailable: 0` or `0%`, `minAvailable: 100%`, or `minAvailable >= replicas` on a multi-replica workload (for example `minAvailable: 2` with `replicas: 2` leaves `0` disruptions allowed and stalls node drains up to 1 hour per node in GKE).                                                                                                                                                 | `unknown` if `minAvailable` is set and the matching workload is absent from the rendered diff and `--context-json` (pass `{"replicas": N}` or check live cluster). N/A when no PDBs exist.                                                                                                                                                                |
| Container resource requests             | Render/diff inspection (`require_resource_requests`) | Any container (or initContainer) in an added or modified `Pod`, `Deployment`, `StatefulSet`, `DaemonSet`, `Job`, or `CronJob` missing `resources.requests.cpu` or `resources.requests.memory`. **Always check directly** because default `preflight` invariants do not inspect missing requests.                                                                                                    | N/A when no pod-bearing objects exist.                                                                                                                                                                                                                                                                                                                    |
| Autopilot CPU-to-memory ratio           | `autopilot_ratio` / render inspection                | On Autopilot targets, container `requests.memory` (GiB) / `requests.cpu` (vCPU) outside `1:1` to `1:6.5` (unless a dedicated compute class applies; verify via docs/MCP).                                                                                                                                                                                                                           | Compute directly from `render` `objects_after` (do not invoke `check --contract /dev/stdin`, and do not re-run `check` with `capability.yaml` since `autopilot_ratio` is not in its four unconditional invariants). N/A on Standard clusters (`--context-json '{"autopilot": false}'`) or PRs with zero pod-bearing objects.                              |
| Memory headroom                         | `memory_headroom` / render inspection                | When p95 working-set metrics are supplied (`--context-json '{"metrics": {...}}'`), container `resources.requests.memory` is below `1.25x` p95 working set.                                                                                                                                                                                                                                          | Compute directly from `render` `objects_before` and `objects_after` (plus any p95 metrics in context). `unknown` if a PR **lowers** memory requests or limits without p95 working-set evidence. N/A when a PR does not add or modify container memory (for example a `ConfigMap`-only PR) or when no p95 metrics are supplied for a non-reduction change. |
| Terraform / OpenTofu / KCC disruption   | `render` `attribute_changes` + `risk.disruption`     | `forces-new` (unless explicitly staged and approved) or `unknown` resource/field/addition without plan JSON. Flag `node-recreate` with required rollout mitigation.                                                                                                                                                                                                                                 | N/A when no `.tf`, `.tofu`, or KCC manifests changed.                                                                                                                                                                                                                                                                                                     |

## 3. Clean PRs vs Blocking PRs

- **Clean PR (for example a single non-sensitive `ConfigMap` key change in a Helm chart):** if `preflight` exits `0`, rendering succeeds with zero `errors` and `has_unknown: false`, no inline credential literal was added, and no pod-bearing containers changed (so `autopilot_ratio`, `memory_headroom`, and `require_resource_requests` are `N/A`), output **`PASS`** with the exact `risk.level` returned by `preflight` (for example `low`, or `medium` when `CONFIGMAP_KEY_MODIFIED` or a `prod/` path applies) and `automerge_eligible` as reported (`false` under the default preflight contract). Do not fabricate blockers on a clean PR.
- **Coding-agent multi-file PRs:** inspect every changed file across the entire PR. Coding-agent PRs frequently bundle multiple independent defects (such as a blocking PDB with `minAvailable == replicas`, a container missing `resources.requests`, and a hardcoded secret literal). Every single defect must appear as its own numbered blocker with a concrete minimal fix.
- **Render errors or unknown invariants:** always fail closed to **`UNKNOWN`** (do not merge), listing the exact render error, missing binary, or missing context.

## 4. PR Review Comment Template

Keep the comment concise, deterministic, and ready to paste onto the PR:

```markdown
<!-- kube-agents-pr-gate:<head_sha_12> -->
<!-- kube-agents-pr-verdict:<PASS|FAIL|UNKNOWN> -->
### PR Risk Gate: <PASS | FAIL (BLOCK) | UNKNOWN>

- **Risk grade:** `<low|medium|high|critical|unknown>` (disruption: `<in-place|drain|node-recreate|forces-new|unknown>`)
- **Rendered formats:** `<comma-separated formats>`
- **Auto-merge eligible:** `<true|false>`

#### Checks

| Check                                             | Status | Finding |
| ------------------------------------------------- | ------ | ------- |
| Inline credentials (`no_secret_values`)           | `PASS` | ...     |
| Privileged containers (`no_privileged`)           | `PASS` | ...     |
| Webhook exclusions (`system_namespaces_excluded`) | `PASS` | ...     |
| PDB disruption (`pdb_allows_disruption`)          | `PASS` | ...     |
| Resource requests                                 | `PASS` | ...     |
| Autopilot ratio (`1:1..1:6.5`)                    | `N/A`  | ...     |
| Memory headroom (`1.25x p95`)                     | `N/A`  | ...     |

#### Blockers and Required Fixes

1. `<file>` (`<Kind/name>`): <concise defect description>. Fix: <exact minimal change>.

#### Receipts

- `<command>` (exit `<code>`)
```

Omit the `Blockers and Required Fixes` items on a `PASS` PR (state `None.`).
