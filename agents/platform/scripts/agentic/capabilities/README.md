# Capability and Policy Runtime (`agentic.capabilities`)

Implements the declarative `kube-agents.capability/v1` pack format and `kube-agents.capability-run/v1` run-plan runtime for `kube-agents`.

## Modules

- `schema.py`: schema constants, exit codes, duplicate-key-rejecting YAML loader, confined path checks (reusing `workspace_paths`), 5-field cron validator, and manifest validation.
- `loader.py`: discovery of built-in packs under `agents/platform/capabilities/<name>/capability.yaml` and repository packs under `<repo>/.kube-agents/capabilities/<name>/capability.yaml`, safe merging that refuses to strip or modify built-in `red_lines`, and full validation across packs, criteria overlays, `blueprint.yaml`, and `intent.yaml`.
- `criteria.py`: criteria default loading plus `.kube-agents/criteria/<pack>.yaml` and runtime overlays, `criteria_bounds` and `strict` enforcement, deterministic 16-hex-char SHA-256 `criteria_revision`, and preview/apply `tune`.
- `blueprint.py`: declarative fleet `blueprint.yaml` (defaults, ordered cohorts, `required_fields`) and `intent.yaml` (compatible with existing `paths:` plus structured `exceptions:` with `expires_at`) diff evaluation against cluster fact dicts.
- `runner.py`: `kube-agents.signal/v1` event matching, `kube-agents.capability-run/v1` run-plan assembly with A2A submission envelope (`a2a.submit.platform.<tier>.<kind>.<run_id>`), untrusted-data framing (reusing `untrusted_text`), deterministic `should-report` policy, and `execute_with_model` helper accepting an injectable model callable.
- `cli.py` / `__main__.py`: JSON-emitting CLI entrypoint.

## CLI Usage

```bash
PYTHONPATH=agents/platform/scripts python3 -m agentic.capabilities <subcommand>
```

Subcommands:

- `list [--builtin-dir <d>] [--repo-dir <d>] [--runtime-overlay-dir <d>] [--kind <k>]`
- `validate [--builtin-dir <d>] [--repo-dir <d>] [--skills-dir <d>]`
- `match-event --signal <file-or--> [--builtin-dir <d>] [--repo-dir <d>]`
- `tune --pack <name> --set <key=val> [--set <key=val> ...] [--reason <txt>] [--repo-dir <d>] [--builtin-dir <d>] [--runtime-overlay-dir <d>] [--apply]`
- `blueprint-diff --blueprint <file> --facts <json-or--> [--intent <file>] [--now <iso-timestamp>]`
- `plan-run --pack <name> --trigger chat|schedule|event|pr [--scope-json <json>] [--signal <file-or-->] [--snapshot <file-or-->] [--repo-dir <d>] [--builtin-dir <d>] [--skills-dir <d>] [--runtime-overlay-dir <d>] [--prompt <text>] [--force-report] [--criteria-changed] [--run-id <id>] [--tier <tier>] [--submit-kind top|child]`
- `should-report --pack <name> --status clean|findings|error [--trigger chat|schedule|event|pr] [--criteria-changed] [--force-report] [--builtin-dir <d>] [--repo-dir <d>]`

### Source Field on `list`

`source` is strictly `builtin` or `repo`. When a repository extends a built-in pack with extra metadata or references, `source` stays `builtin` (because built-in `red_lines` govern the pack), `sources` is `["builtin", "repo"]`, and `repo_extended` is `true`.

### Exit Codes

- `0`: success (including valid `validate` and completed `blueprint-diff`).
- `1`: unexpected runtime error.
- `2`: invalid CLI argument, malformed input, missing pack, or schema validation failure.
- `3`: policy refusal (weakened or stripped `red_lines`, forbidden override keys, locked criteria, `criteria_bounds` violation, unknown key under `strict: true`, or disallowed scope override).

### Clean-Run Reporting

- `error` and `findings` always report.
- `clean` runs under `chat` always report.
- `clean` runs for `advisory`, `responder`, `transformer`, and `preflight` always report.
- `clean` runs for `audit` and `optimizer` are silent unless `--force-report` or `--criteria-changed` is set.
