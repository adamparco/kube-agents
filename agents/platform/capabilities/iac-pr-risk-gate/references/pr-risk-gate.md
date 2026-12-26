# IaC PR Risk Gate

Run this gate on human and coding-agent pull requests touching Helm, Kustomize, plain YAML, Terraform/OpenTofu, or Config Connector (KCC). Evaluate **every** check and report **every** defect; never stop after the first failure.

## 1. Required Commands

Run `preflight --format json` first on small PRs, or on large PRs run a single `render --summary --out /opt/data/scratch/render.json` and then `check --rendered /opt/data/scratch/render.json` (do **not** run `preflight` and `render` in parallel, which doubles monorepo rendering). Pass explicit `--base` and `--head` (for example `main` and `HEAD`; omitting `--base` uses `HEAD~1`, omitting `--head` reads the working tree). If `changed_files` is empty for `main`..`HEAD`, retry once with `--base HEAD~1 --head HEAD`. Only run `render` after `preflight` on small PRs when deeper rendered-object inspection is needed. Do not run `--help`, do not pass `--contract /dev/stdin`, and do not run `agentic.capabilities show` or redundant `check` calls once `preflight` (or `render --summary` + `check --rendered`) provides the diff and verdict.

```bash
# Small PRs: run default preflight first (renders + evaluates 4 universal invariants + grades risk)
python3 -m agentic.verify preflight --repo <dir> --base <base> --head <head> --format json

# Large PRs: render once to a summary/file, then check the rendered artifact (do not double-render)
python3 -m agentic.verify render --repo <dir> --base <base> --head <head> \
  --summary --out /opt/data/scratch/render.json
python3 -m agentic.verify check --contract <contract-path> \
  --rendered /opt/data/scratch/render.json --receipts <receipts-path>
```

When running `agentic.verify check` or `agentic.verify preflight` against a contract that sets `require_receipts: true` (including this pack's `capability.yaml`), pass a JSON receipts array via `--receipts <receipts-path>` (both `check` and `preflight` accept `--receipts`, or `{"receipts": [...]}` via `--context-json`):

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
| PodDisruptionBudget eviction allowance  | `pdb_allows_disruption`                              | `maxUnavailable: 0` or `0%`, `minAvailable: 100%`, or `minAvailable >= replicas` on a multi-replica workload (for example `minAvailable: 2` with `replicas: 2` leaves `0` disruptions allowed and can stall voluntary drains).                                                                                                                                                                      | `unknown` if `minAvailable` is set and the matching workload is absent from the rendered diff and `--context-json` (pass `{"replicas": N}` or check live cluster). N/A when no PDBs exist.                                                                                                                                                                |
| Container resource requests             | Render/diff inspection (`require_resource_requests`) | Any container (or initContainer) in an added or modified `Pod`, `Deployment`, `StatefulSet`, `DaemonSet`, `Job`, or `CronJob` missing `resources.requests.cpu` or `resources.requests.memory`. **Always check directly** because default `preflight` invariants do not inspect missing requests.                                                                                                    | N/A when no pod-bearing objects exist.                                                                                                                                                                                                                                                                                                                    |
| Autopilot CPU-to-memory ratio           | `autopilot_ratio` / render inspection                | On Autopilot targets, container `requests.memory` (GiB) / `requests.cpu` (vCPU) outside `1:1` to `1:6.5` (unless a dedicated compute class applies; verify via docs/MCP).                                                                                                                                                                                                                           | Compute directly from `render` `objects_after` (do not invoke `check --contract /dev/stdin`, and do not re-run `check` with `capability.yaml` since `autopilot_ratio` is not in its four unconditional invariants). N/A on Standard clusters (`--context-json '{"autopilot": false}'`) or PRs with zero pod-bearing objects.                              |
| Memory headroom                         | `memory_headroom` / render inspection                | When p95 working-set metrics are supplied (`--context-json '{"metrics": {...}}'`), container `resources.requests.memory` is below `1.25x` p95 working set.                                                                                                                                                                                                                                          | Compute directly from `render` `objects_before` and `objects_after` (plus any p95 metrics in context). `unknown` if a PR **lowers** memory requests or limits without p95 working-set evidence. N/A when a PR does not add or modify container memory (for example a `ConfigMap`-only PR) or when no p95 metrics are supplied for a non-reduction change. |
| Terraform / OpenTofu / KCC disruption   | `render` `attribute_changes` + `risk.disruption`     | `forces-new` (unless explicitly staged and approved) or `unknown` resource/field/addition without plan JSON. Flag `node-recreate` with required rollout mitigation.                                                                                                                                                                                                                                 | N/A when no `.tf`, `.tofu`, or KCC manifests changed.                                                                                                                                                                                                                                                                                                     |

### What the checks establish

- Compare each container's CPU and memory request with the corresponding limit in like units. For a native workload, `RESOURCE_REQUEST_EXCEEDS_LIMIT` is a merge blocker even if the ratio passes. In **Runtime disruption** and **Blast Radius**, say that Kubernetes rejects the invalid specification before rollout. The rejected object cannot evict or restart existing Pods. Attribute a `drain` only to an independent change that can move Pods. After correcting the bounds, scheduling pressure depends on capacity; it is not an observed outage.
- Check newly added sidecars and init containers too. Compare exact quantities (`1001m` CPU equals `1.001` cores; `400m` memory is 0.4 bytes, not 400 MiB). Hold unverified quantities. Scope effects to each object: an immutable Job template edit does not itself destroy and recreate the rejected Job. A separate Deployment image change can roll Pods even with a mutable tag. Scaling to zero removes replicas; it does not move them to another node.
- An unsupported YAML anchor or alias is a static parser limitation, not proof the API rejects YAML. Keep that gap separate from a proven admission failure. Recommend an authorized owner check the rendered fix against the target with `kubectl --context <ctx> -n <ns> apply --dry-run=server -f <manifest>`. Do not execute it during review. A client-only dry run cannot establish admission, and a server dry run cannot establish availability.
- A PDB limits voluntary evictions through the eviction API. A zero allowance can stall a drain. A positive snapshot does not prove traffic is healthy or a drain will complete. Check affected Pods, matching selectors in their namespaces, replacement placement and fresh allowance. For operator-controlled drains, repeat before each eviction the operator initiates and wait for Ready replacements. For managed node upgrades, GKE controls evictions: run those checks before rollout, monitor operation and workload health and escalate stalls. Upgrade strategy, repair and autoscaler scale-down have different behavior. Do not infer a common timeout or forced eviction.
- Verify the right objects: `kubectl --context <ctx> -n <ns> get deployment/<workload> pdb/<budget> -o yaml` using each manifest's own name. Compare `status.readyReplicas` to the desired count and inspect PDB `status.currentHealthy`, `desiredHealthy` and `disruptionsAllowed`. `maxUnavailable: 1` is not a live allowance. A Pod selector applies to Pods; use `-l` on other kinds only when their own `metadata.labels` match.
- Compute the configured ratio even when the target is unknown. Keep a failed bound blocking; mark missing applicability evidence, never substitute a guessed mode. A static mismatch is not proof of admission rejection, mutation, rounding or billing. Check workload mode, compute class and bursting support before sizing. A general-purpose Autopilot bound does not govern ordinary Standard workloads.
- A Service with no workload in the diff can select existing Pods in its namespace. Report the configured selector and port mapping. Check live EndpointSlices for endpoint counts. Verify matching Ready Pods and the target listener before claiming traffic success. Missing live evidence alone does not fail an otherwise clean static Service review.

## 3. Clean PRs vs Blocking PRs

- **Clean PR (for example a single non-sensitive `ConfigMap` key change in a Helm chart):** if `preflight` exits `0`, rendering succeeds with zero `errors` and `has_unknown: false`, no inline credential literal was added, and no pod-bearing containers changed (so `autopilot_ratio`, `memory_headroom`, and `require_resource_requests` are `N/A`), output **`PASS`** with the exact `risk.level` returned by `preflight` (for example `low`, or `medium` when `CONFIGMAP_KEY_MODIFIED` or a `prod/` path applies) and `automerge_eligible` as reported (`false` under the default preflight contract). Do not fabricate blockers on a clean PR.
- **Coding-agent multi-file PRs:** inspect every changed file across the entire PR. Coding-agent PRs frequently bundle multiple independent defects (such as a blocking PDB with `minAvailable == replicas`, a container missing `resources.requests`, and a hardcoded secret literal). Every single defect must appear as its own numbered blocker with a concrete minimal fix.
- **Render errors or unknown invariants:** fail closed to **`UNKNOWN`** (do not merge) unless a confirmed blocker already requires **`FAIL`**. List the exact render error, missing binary, or missing context separately.

## 4. PR Review Comment Template

Build the check rows from the actual results, not from expectations or the aggregate verdict. Each executed `agentic.verify check` needs a `Contract: <pack-slug>` row and its own one-line receipt including `--contract .../<pack-slug>/capability.yaml`, exit code and verdict. Copy individual assertion statuses independently. For `check` and `preflight`, `0` means `PASS`, `1` means `FAIL`, and `3` means `UNKNOWN`. A missing or inconsistent receipt is a verification gap, not a pass. A successful render is not a successful check. Use `N/A` only for a genuinely inapplicable check that was not run. Missing advisory inputs cannot turn an executed contract's `UNKNOWN` into `PASS` or `N/A`.

Count the displayed status rows once each, including distinct contract and assertion rows. Keep failed, unknown and N/A totals separate, including zeros. A confirmed failure wins over an unknown at the merge gate; keep both rows and explain unresolved evidence separately. Base the headline's blocker count on distinct fixes, not the number of failing checks or receipts. If no matching sync was found, name the paths, applications and triggers inspected and state what remains unchecked. Do not conclude the merge only changes Git.

Follow `capabilities/_shared/human-friendly-output.md` (Template C). Keep the two machine-parsed HTML comments on **lines 1 and 2** (outside code fences). Always lead with a plain-English headline, separate **Merge decision** from **Runtime disruption** (explain that `in-place` means "no pod restarts expected", not "safe to merge"), put **What to fix before merging** _above_ the collapsed check table, and show fixes as fenced `diff` blocks (not `suggestion` blocks, which GitHub ignores on conversation comments). Put raw `SCREAMING_SNAKE_CASE` risk codes, `automerge_eligible`, matched pack slugs, passed/N/A checks, and command receipts inside `<details>`. On a `PASS` PR, keep the visible body ultra-short (~6-8 lines) and never write stray `BLOCK MERGE` or `Status: FAIL` lines outside code fences.

```markdown
<!-- kube-agents-pr-gate:<head_sha_12> -->
<!-- kube-agents-pr-verdict:<PASS|FAIL|UNKNOWN> -->

## PR Check: <Passed | Blocked - N issue(s) to fix before merging | Could not verify - info needed>

<1 plain-English sentence summarizing what this PR changes and why it passed, is blocked, or could not be verified.>

- **Merge decision (Verdict):** `<PASS|FAIL|UNKNOWN>` - <plain-English action>
- **Runtime disruption:** <plain-English restart/rebuild impact> (`<in-place|drain|node-recreate|forces-new|unknown>`)
- **Risk level:** `<low|medium|high|critical|unknown>`

## What to fix before merging

1. **<Plain-English defect title>**
   - **Where:** `<file>` (`<Kind/name>`, `<field>`)
   - **Why it matters:** <1 plain-English sentence explaining the real-world risk>
   - **How to fix:** <exact minimal fenced `diff` block or command>

## Blast Radius

- **If merged as-is:** <scope of the reviewed diff and conditional impact, not assumptions about live traffic>
- **How to undo:** <what reverting restores, remaining effects and verification; rotate any committed credential>

<details>
<summary>All checks and technical details (<passed> passed, <failed> failed, <unknown> unknown, <na> N/A)</summary>

| Check                   | Status               | Finding                            |
| ----------------------- | -------------------- | ---------------------------------- |
| Contract: `<pack-slug>` | `<recorded verdict>` | <evidence or gap>                  |
| <individual check name> | `<actual status>`    | <finding or reason not applicable> |

- **Commit:** `<head_sha_12>` | **Rendered formats:** `<comma-separated formats>` | **Auto-merge eligible:** `<true|false>`
- **Internal signals:** `<risk codes or none>`
- **Checks run (packs):** `<matched pack slugs>`
- **Receipts:** `python3 -m agentic.verify check --contract .../<pack-slug>/capability.yaml ...` (exit `<code>`, verdict `<recorded verdict>`)

</details>
```

Omit `## What to fix before merging` on a `PASS` PR. Keep `## Blast Radius` to one line describing the verified scope and any material uncertainty.
