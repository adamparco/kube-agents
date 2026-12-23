# Universal Verification Gate (`agentic.verify`)

`agentic.verify` implements the `kube-agents.verify/v1` verification gate,
multi-format offline renderer, cross-platform autonomy state controller,
emergency kill switch, and the stdlib-only `declarative_recipe` helper used by
`edit-manifest` fix recipes.

## Exit Codes

- `0`: `pass` (all assertions passed, zero `fail`, zero `unknown`)
- `1`: `fail` (one or more assertions failed)
- `2`: invalid arguments, unreadable input, or malformed contract
- `3`: `unknown` (missing binary, unrendered template, missing metric, or empty contract without `allow_empty: true`)

`unknown` never counts as `pass`.

## Subcommands

Run from the repository root with `PYTHONPATH=agents/platform/scripts python3 -m agentic.verify`:

```bash
# Render YAML, Helm, Kustomize, Terraform/OpenTofu, and KCC changes
python3 -m agentic.verify render --repo . --base origin/main --head HEAD

# Evaluate a verify contract or capability.yaml (outputs kube-agents.verify/v1 JSON)
python3 -m agentic.verify check --contract verify.yaml --repo . --base origin/main --head HEAD --receipts receipts.json

# Run PR preflight (Markdown summary for PR comments, or --format json)
python3 -m agentic.verify preflight --repo . --base origin/main --head HEAD

# Cross-platform autonomy control (Slack IDs, emails, or generic actor IDs)
python3 -m agentic.verify autonomy status --state-file /tmp/dial.json
python3 -m agentic.verify autonomy pause --actor oncall@example.com --reason "upgrade freeze" --state-file /tmp/dial.json
python3 -m agentic.verify autonomy resume --actor oncall@example.com --reason "freeze ended" --state-file /tmp/dial.json

# Emergency kill switch (dry-run by default; pass --execute to pause and clear marks)
python3 -m agentic.verify killswitch --repo owner/gitops --forge github --actor oncall@example.com --reason "incident" --execute
```

## Runtime Notes

- `__init__.py` and `declarative_recipe.py` are strictly stdlib-only (plus `fix_recipes.yaml_edit`) so `fix_recipes/<kind>/fix.py` and `checks.py` stay importable without PyYAML or `requests`.
- `invariants.py` never invokes `eval`, `exec`, or `compile`.
- `killswitch.py` works across `github`, `gitlab`, `gitea`, `bitbucket`, `bitbucket-datacenter`, and `azure-devops` (via `--via-broker` or directly via `providers` and `vcs_broker.clear_automerge_marks_for_forge`). On GitLab it posts `canceled` rather than `pending` when revoking `kube-agents/auto-merge` so human merges are not blocked by "Pipelines must succeed".
- `autonomy.py` fails closed when `KUBEAGENTS_AUTONOMY_ADMINS` is unset or `none`; set it to a comma-separated list of authorized actor IDs before mutating autonomy state.
- `render`, `check`, and `preflight` default to `--max-changed-files 500` (failing closed above the limit) and include untracked non-ignored files when diffing the working tree (`--head` omitted).
