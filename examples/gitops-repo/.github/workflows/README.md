# .github/workflows/ — the actuation pipeline (customer's CI/CD)

kube-agents is **unopinionated** about CI/CD (06 §4). This directory holds the customer's pipeline
that, **on merge**, applies changed paths to the target — `kubectl apply` for K8s/KCC YAML,
`terraform apply` for HCL — using **least-privilege deploy credentials scoped per target**. Agents
hold no write credentials; the pipeline is the sole privileged writer (03 §4).

Reference workflows (added in later phases):

- [kube-agents-pr-gate.yml](kube-agents-pr-gate.yml) runs on PRs. See [Require the PR check](#require-the-pr-check) for the two delivery options and repository settings.
- `apply.yml` — apply merged `clusters/**` / `fleet/**` artifacts to their target (Phase 1).
- `review-gate.yml` — run the `review-security-k8s-*` suite via a headless harness runner on PRs
  touching guarded paths; block merge on unmitigated high/critical findings (Phase 5, 06 §7).

GitHub Actions is the reference; CircleCI/Jenkins/Argo/Flux/Atlantis are equally valid (06 §4).

`kubectl apply` renders no Helm chart. For charts, and for workloads on a cluster created in the
same pull request, pair this pipeline with a reconciler that syncs the repository:
[Reconciler](../../README.md#reconciler) in the layout README names the recommended one. With it in place, this pipeline stops
applying `clusters/*/namespaces/`, which Config Sync then owns.

## Require the PR check

1. Copy this workflow to the GitOps repository. Set the repository variable
   `KUBE_AGENTS_BOT_LOGIN` to the reviewing GitHub App login (the existing
   `GITOPS_BOT_AUTHOR` variable is also recognized). Use the bot account, not
   the operator's GitHub username.
2. Choose the delivery path:
   - `KUBE_AGENTS_PR_GATE_DELIVERY=webhook` (default): set `KUBE_AGENTS_API_URL`
     to the HTTPS endpoint reachable by the runner and `KUBE_AGENTS_API_KEY` as
     an Actions secret. Do not expose the cluster Service to the internet to
     set up the check. Fork jobs without this secret fail closed.
   - `KUBE_AGENTS_PR_GATE_DELIVERY=watcher`: the job only reads GitHub
     comments. Use this when the installed repository watcher already reviews
     pull requests. No gateway URL or key is needed. The check starts on the
     PR event but review can take a full watcher interval plus processing time.
3. Confirm Actions is running. Leave `KUBE_AGENTS_PR_GATE_FAIL_OPEN` unset
   or false. `KUBE_AGENTS_PR_GATE_WAIT_SEC` defaults to 1200 (20 minutes),
   with a maximum of 1320. A zero wait is only for webhook notifications.
   A fail-open or notification-only run is named `kube-agents-advisory`;
   never require that name as proof of review.
4. Confirm a test change gets a failing `kube-agents-preflight` check and a
   corrected head gets a passing one. Require **kube-agents-preflight** from
   GitHub Actions in the [default branch ruleset](../branch-protection.md).
   A green check alone does not prevent a merge on an unprotected branch.
   If the repository plan does not support protection or Actions cannot run,
   do not enable automatic merging.

A passing result needs the configured Bot's matching revision marker on line
one and a structured PASS on line two. The job does not skip agent-authored
branches. A watcher that excludes its own proposals cannot approve them by
itself. Those heads need an independent trusted review that posts the required
verdict; otherwise the check times out and blocks. A risk label, a previous
head's PASS, or an informational risk status is not a substitute.
