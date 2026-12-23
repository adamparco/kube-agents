# .github/workflows/ — the actuation pipeline (customer's CI/CD)

kube-agents is **unopinionated** about CI/CD (06 §4). This directory holds the customer's pipeline
that, **on merge**, applies changed paths to the target — `kubectl apply` for K8s/KCC YAML,
`terraform apply` for HCL — using **least-privilege deploy credentials scoped per target**. Agents
hold no write credentials; the pipeline is the sole privileged writer (03 §4).

Reference workflows (added in later phases):

- `kube-agents-pr-gate.yml` - real-time PR push trigger (`POST /v1/signals/github-pr`) that can be
  marked as a required status check in branch protection (pair with a runner calling
  `python3 -m agentic.verify preflight` from the platform image) so fast GitHub auto-merge cannot
  bypass review between 10-minute `pr_risk_gate` polling ticks. Note that `KUBE_AGENTS_API_URL`
  must point at an operator-exposed endpoint (or self-hosted runner route) reaching the
  `ClusterIP` platform-agent Service on port `8642` (Bearer-authenticated via `agent-api-auth`).
- `apply.yml` — apply merged `clusters/**` / `fleet/**` artifacts to their target (Phase 1).
- `review-gate.yml` — run the `review-security-k8s-*` suite via a headless harness runner on PRs
  touching guarded paths; block merge on unmitigated high/critical findings (Phase 5, 06 §7).

GitHub Actions is the reference; CircleCI/Jenkins/Argo/Flux/Atlantis are equally valid (06 §4).

`kubectl apply` renders no Helm chart. For charts, and for workloads on a cluster created in the
same pull request, pair this pipeline with a reconciler that syncs the repository:
[Reconciler](../../README.md#reconciler) in the layout README names the recommended one. With it in place, this pipeline stops
applying `clusters/*/namespaces/`, which Config Sync then owns.
