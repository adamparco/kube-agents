# Branch protection / ruleset (review gate — 06 §7, 07 Phase 0)

Branch protection is a GitHub **repository setting**, not code — enabling it is a customer/admin step
when this GitOps repo is forked. This file documents the required ruleset so the review half of Phase 0
acceptance (A3) is satisfied end to end.

## Required ruleset on the default branch

- **Require a pull request before merging** — no direct pushes.
- **Require review from Code Owners** — so edits to guarded paths pull in the teams in
  [`CODEOWNERS.example`](../CODEOWNERS.example) (a template with `@your-org/*` placeholders; copy it to
  `CODEOWNERS` and substitute real teams when forking this repo — GitHub only activates a file named
  `CODEOWNERS`). Guarded globs: `**/provisioning/**`, `**/agents/**`, `**/namespaces/**`,
  `**/policy/**`, `knowledge/**`, `.kube-agents/**`, and agent config / `SOUL.md`.
- **Require status checks to pass**: select `kube-agents-preflight` from GitHub Actions
  alongside the actuation pipeline's validation. [Configure and test the workflow](workflows/README.md#require-the-pr-check)
  first. A comment or advisory job is not a required check.
- **Dismiss stale approvals on new commits**; **require branches up to date**; **no bypass** for the
  guarded paths (admins included).

## Why both this and the ValidatingAdmissionPolicy

Defense in depth: human review + CI here catch a bad change **before** merge; the agent-RBAC
`ValidatingAdmissionPolicy` the harness installs (see [../policy/README.md](../policy/README.md))
rejects it **at apply time even if merged anyway** (03 §11). Phase 0 acceptance A3 requires both
halves — and the admission half does not cover everything review does, so neither is optional.

## Enabling

In Settings → Rules → Rulesets, create or edit the active default branch ruleset and
select the required check from the expected App. Verify enforcement on a new head
without merging it. For a private organization repository, check that the plan
supports protected branches and Actions has available capacity. Do not remove
existing requirements when adding this check.
