# Human-Friendly Output Standard (PRs, Issues, Reviews, and Chat)

Write like a helpful, experienced platform engineer writing for a teammate who may not know Kubernetes or GKE deeply. Keep every message clear, grounded in evidence, and immediately actionable, while preserving exact machine-parsed markers and searchable identifiers.

## Core Writing Rules

1. **Bottom line first.** In 1-2 short sentences state the measured impact, target and decision. Lead with the earliest deadline. If impact was not measured, say so instead of claiming everything works. Put the owner's first unchecked action within 120 visible words, before background, counts or tables.
2. **Plain English first, exact token in parentheses.** On first mention of any Kubernetes/GKE term, acronym, or status code, explain it briefly in plain English and keep the exact identifier in parentheses so engineers can search and run commands (for example, `a rule limiting how many copies of an app can stop at once (PodDisruptionBudget)`).
3. **Never narrate internal harness mechanics.** Do not write phrases like `Simulated unattended run`, `This Pull Request was generated automatically by the Platform Agent control plane`, `Ran capability pack X in pre-pr mode`, `Normalized external signal`, or `kube-agents.verify/v1` in visible prose or headings.
4. **No raw `SCREAMING_SNAKE_CASE` enums or internal pack slugs above the fold.** Translate risk codes, pricing sources, and invariant names into plain English. Keep exact enum codes, pack slugs, `run_id`, `snapshot_id`, `automerge_eligible`, `criteria_revision`, and SHA-256 hashes inside a collapsed `<details>` block on GitHub/GitLab.
5. **Answer five questions on every PR and issue:**
   - What happened or changed?
   - Why does it matter, and what happens if you leave it alone?
   - What is the risk, blast radius, and how do you undo or roll back?
   - Who needs to act, and what are the exact steps (use `- [ ]` checkboxes)?
   - How do you verify it worked (copy-pasteable read-only command plus expected output)?
6. **Separate decisions from runtime impact, and estimates from verified savings.**
   - On PR reviews, separate **Merge decision** (`PASS` / `FAIL` / `UNKNOWN`) from **Runtime disruption** (`in-place` means "no pod restarts expected", NOT "safe to merge").
   - Never add `modeled_monthly_usd` (pre-merge estimate) and `verified_monthly_usd` (confirmed after merge, always `$0.00` until verified).
7. **Match the surface (progressive disclosure).**
   - **GitHub / GitLab (PR, issue, PR comment):** Put the summary, blockers/actions, rollback, and verification command above the fold. Tuck raw command output, passed/N/A checks, SHA-256 digests, and internal metadata inside `<details><summary>...</summary>` with a blank line after `</summary>` and before `</details>` so Markdown renders cleanly inside.
   - **Chat (Web Console, Slack, Google Chat):** Never emit `<details>`, `<!-- ... -->` HTML comments, wide tables (more than 3 columns), or raw 64-character SHA-256 hashes. Stay under **2,000 characters** (hard ceiling **3,500 characters**; Google Chat truncates at 4,000). When you opened a PR or issue, post a short summary + owner + link in chat and leave the full detail on the PR or issue.
8. **Clean headings, tables, and diffs.**
   - Never use `#` (H1) inside a PR or issue body (GitHub renders the title as H1). Start at `##` and do not skip levels or put `###` before `##`.
   - Keep table cells to one short phrase; move multi-sentence explanations into bullets or checkboxes below the table.
   - Never put `# TODO(human)` in a heading or table header (write `Decisions needed`).
   - In PR conversation comments (`vcs.py proposal comment`), show code fixes using fenced `diff` blocks preceded by the exact file path and field name. Do not use `suggestion` blocks in conversation comments because GitHub only activates them on inline review threads.
9. **Fleet-scale readability (10 to 1,000+ clusters).** Never dump a 100- or 1,000-row table into one issue, PR, or chat reply. When a finding affects more than 10 targets, lead with the total count, group by environment/region/cohort, show the top 10 highest-impact rows (plus `... and N more`), roll out fixes in bounded canary/staging/prod waves, and place the full grouped inventory inside a collapsed `<details>` block (capped at 50 rows with a pointer to the artifact or query).
10. **Clean punctuation and zero decorative filler.** Never use em dashes (U+2014), spaced en dashes (U+2013), or decorative emojis (such as rockets, sparkles, or checkmarks). Use periods, commas, parentheses, colons, ASCII hyphens (`-`), or `->`. Never fabricate missing timestamps or user counts; write `unknown (not recorded in receipts)`. Never echo raw secret values (`<REDACTED>` only).

## Outcome receipts (ledger only)

1. For an already required, authorized live read, prefer `agentic.fleet_query k8s`, `gcp` or `knowledge` when it can answer the question. Retain its `receipt_bundle` unchanged, including from `--summary` or `--out` (one per project under `results` for multi-project GCP). For saved JSON, `jq -c '.receipt_bundle // .results[]?.receipt_bundle | objects'` extracts only bundles. Never rerun a read just to obtain evidence.
2. Before reporting or returning `[SILENT]`, when recording the run with `record_outcome` or `agentic.ledger record`, set `outcome.receipt_bundles` to a list of those intact objects from this run (up to 32). Do not duplicate those reads in `command_receipts`. Keep verification inputs separate. Never send raw output, credentials, excerpts or bundles to chat.
3. Skip bundle import for unsupported commands or cut-off bundles. Use `command_receipts` for those reads with a safe operation label and observed exit code only. Never reconstruct `stdout_sha256` or `timestamp` from the command, `receipt_summary.sha256`, a file hash, excerpt or run time. Missing evidence stays missing.

## Machine-Parsed Markers (Keep Exact, Invisible on GitHub/GitLab)

- **PR review comments:** Keep `<!-- kube-agents-pr-gate:<head_sha_12> -->` on line 1 and `<!-- kube-agents-pr-verdict:<PASS|FAIL|UNKNOWN> -->` on line 2 (outside code fences). On `PASS` comments, never write stray `BLOCK MERGE` or `Status: FAIL` lines outside code fences.
- **Proactive issues and PRs:** Keep `<!-- kube-agents-finding:<pack>:<fingerprint> -->` on line 1. Never place HTML comments in chat replies.
- **Self-triage protection labels:** Keep `kube-agents:advisory` on advisory, postmortem, and deferred-wave rollup issues (using line-1 marker `<!-- kube-agents-finding:<pack>:deferred-waves -->` for deferred-wave rollups) and `kube-agents:migration` on migration discovery issues so automated issue triage skips them.

## Quick Plain-English Glossary (Use on First Mention)

| Term                                                  | Plain-English explanation                                                                                                                                                                            |
| ----------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `PDB` (`PodDisruptionBudget`)                         | rule limiting how many copies (pods) of an app can stop at once during upgrades or maintenance                                                                                                       |
| `HPA` / `VPA` / `KEDA`                                | autoscalers: add/remove copies (`HPA`), resize CPU/memory requests (`VPA`), or scale on events (`KEDA`)                                                                                              |
| `Ingress` / `Gateway` / `HTTPRoute`                   | routing rules that send incoming HTTP/HTTPS traffic to apps (`Gateway`/`HTTPRoute` is the newer replacement for `Ingress`)                                                                           |
| `ReferenceGrant`                                      | cross-namespace permission letting a route or gateway in one namespace use a Service or TLS certificate in another                                                                                   |
| `35.191.0.0/16`, `130.211.0.0/22`                     | Google Cloud load-balancer health-check IP ranges (must be allowed so traffic is not marked unhealthy)                                                                                               |
| `fsGroupChangePolicy: OnRootMismatch`                 | updates disk file ownership only when the top folder differs, avoiding slow pod startups on large volumes                                                                                            |
| `PVC` / `PV` / `StorageClass`                         | storage disk request (`PVC`), backing disk (`PV`), and disk profile (`StorageClass`)                                                                                                                 |
| `WaitForFirstConsumer` vs `Immediate`                 | creates a disk in the same zone where the pod actually lands instead of picking a zone upfront                                                                                                       |
| `RWO` / `RWX`                                         | disk attached to one node at a time (`ReadWriteOnce`) vs shared across many nodes (`ReadWriteMany`)                                                                                                  |
| `volumeClaimTemplates` (`VCT`)                        | template for per-pod persistent disks in a StatefulSet (Kubernetes blocks shrinking or editing it in place)                                                                                          |
| `Cilium` / `CiliumEndpoint` / `anetd`                 | GKE Dataplane V2 networking engine and its per-pod network identity record                                                                                                                           |
| `KCC` (Config Connector)                              | manages Google Cloud resources (like IAM bindings or GKE clusters) as Kubernetes YAML files                                                                                                          |
| `OpenVEX`                                             | signed vendor note stating whether a known vulnerability (CVE) actually affects a specific product                                                                                                   |
| `CUD` (Committed Use Discount)                        | 1- or 3-year Google Cloud commitment that lowers hourly prices                                                                                                                                       |
| `WIF` / `KSA` / `GSA`                                 | Workload Identity Federation: lets a Kubernetes app identity (`KSA`) act as a Google Cloud service account (`GSA`) without static keys                                                               |
| `PodMonitoring`                                       | config telling Managed Service for Prometheus (`GMP`) which metrics to scrape from an app and how often                                                                                              |
| `hostNetwork` / `hostPID` / `hostIPC`                 | lets a container share the underlying VM's network, process list, or shared memory (weakens isolation; blocked on Autopilot)                                                                         |
| `hostPath`                                            | mounts a folder directly from the host VM into a container                                                                                                                                           |
| `privileged: true`                                    | gives a container near-full root access to the host VM                                                                                                                                               |
| `automountServiceAccountToken`                        | mounts a Kubernetes API login token into a pod automatically; turning it off limits blast radius when the app does not call the API                                                                  |
| `PLEG` / `conntrack` / `gcfsd`                        | node runtime internals: kubelet container health loop (`PLEG`), Linux active-connection table (`conntrack`), GKE Image Streaming service (`gcfsd`)                                                   |
| `EOSS` / `emulatedVersion`                            | End of Standard Support for a GKE minor version (triggers auto-upgrade or Extended channel surcharge); `emulatedVersion` keeps older API behavior while soaking a newer control plane                |
| `Guaranteed` / `Burstable` / `BestEffort`             | Kubernetes eviction priority tiers (`Guaranteed` = requests equal limits, evicted last; `BestEffort` = neither set, evicted first)                                                                   |
| `CMEK`                                                | Customer-Managed Encryption Key (an encryption key you control in Cloud KMS)                                                                                                                         |
| `RPO` / `RTO`                                         | maximum acceptable data loss window between backups (`RPO`) and target time to restore (`RTO`)                                                                                                       |
| `TTD` / `TTM` / `TTR`                                 | time to detect, time to mitigate, and time to fully resolve an incident                                                                                                                              |
| `MIG` / `DWS Flex Start`                              | splitting one GPU into isolated slices (`MIG`); discounted short-term GPU capacity scheduled when available (`DWS Flex Start`)                                                                       |
| `in-place` / `drain` / `node-recreate` / `forces-new` | runtime disruption: `in-place` (no pod restart expected), `drain` (pods evicted), `node-recreate` (VMs rebuilt; ephemeral storage lost), `forces-new` (replacement risk or immutable edit rejection) |
| `modeled` vs `verified` savings                       | `modeled_monthly_usd` = estimate before merge; `verified_monthly_usd` = actual savings confirmed after merge (`$0.00` until verified)                                                                |

### Count targets before grouping

When combining different inventories or timelines, keep an internal fact table: `kind | identity and scope | field/value | observation time or window | source and coverage`. Join only on matching identities and compatible time windows. A projected blank is not `false`, a missing row is not zero unless coverage is complete, and a snapshot is not a history. Cite the decisive rows, not the whole table.

Derive titles, tables and deferrals from the same ungrouped findings. Count distinct cluster identities (including project and location when needed), namespace instances within each cluster, and distinct targets per finding type. One table row can cover many clusters; one target can have multiple findings. Separate scanned, unscanned, excluded and report-only targets. Check sums only for disjoint sets.

Use `agentic.fleet_query analyze` on the full inventory before truncating. Example `--code` for `targets` (one row per cluster, optional namespace and object, and finding `type`) and `ceilings` (per-resource `[used, hard]` pairs in matching units for one namespace). Include the pod count. Report missing or zero denominators as unknown; never infer total headroom from CPU alone.

```python
rows = data["targets"]
counts = {}
for row in rows:
    key = (row["cluster"], row.get("namespace"), row.get("object"))
    counts.setdefault(row["type"], set()).add(key)
result = {
    "clusters": len({r["cluster"] for r in rows}),
    "namespaces": len({(r["cluster"], r["namespace"]) for r in rows if r.get("namespace")}),
    "by_type": {kind: len(keys) for kind, keys in counts.items()},
    "percent": {k: round(100 * used / hard, 2) if used is not None and hard and hard > 0 else None for k, (used, hard) in data.get("ceilings", {}).items()},
}
```

### Publish only reviewable findings

- Keep the line-1 marker. Check the body before submission: `python3 -m agentic.formatting lint --surface issue <body-file>` (use `pr` before attaching evidence). Correct errors and retry with the same marker. If evidence is missing, name the gap instead of inventing a result or removing the marker.
- Check the target's declared intent, including deliberate test fixtures. Link related open issues and PRs. When recommendations overlap, name one decision owner, reconcile competing plans and link the existing work instead of repeating it. Link an existing rollup from the PR; if the rollup comes later, link back on the next authorized update.
- Use read-only checks with an explicit cluster context per command and expected output for each target. Separate workload and management clusters. Distinguish observed status from rollout success. Do not offer commands for live changes, deletion approvals, forced cleanup or upgrades. For pruning, have the owner recheck the entire pending set, revision and deletion behavior; stop on any mismatch. Hand off external resources to their owners.
- Explain what reverting Git actually restores, whether that path syncs and prunes, and what remains changed. Mention repeat outages, already admitted objects, non-shrinkable disks, released addresses or external actions when relevant. A snapshot is not a tested rollback.

## Surface Templates

### Template A: Pull Request (`submit_suggestion.py submit --body-file`)

**Title:** `<Action verb> <plain-English change> for <target> (<optional impact>)`
(Example: `Allow 1 pod eviction during upgrades for payments-api`; avoid internal suffixes like `(conformance-auditor pre-pr)`.)

Note: `submit_suggestion.py` appends `## Evidence` and `**Verify after merge:**` automatically, so do not duplicate those headings in `--body-file`.

```markdown
<!-- kube-agents-finding:<pack>:<fingerprint> -->

<Target, concrete change and impact. Link the parent issue if available.>

## Before you merge

- [ ] <Owner: confirm scope, prerequisites and acceptable interruption before marking ready.>
- [ ] <Check repository rules: marking ready may trigger automatic merge.>

<Proposal checks only: state actual result, missing checks and what has not been tested live.>

## Why this matters

- **Problem today:** <what is misconfigured or risky, with exact observed value>
- **If left unfixed:** <concrete consequence, e.g., upgrades stall up to 1 hour per node, or ~$X/mo wasted>
- **Who should review:** <team/owner from CODEOWNERS or labels, or Platform team (no explicit owner found)>

## Summary of changes

- `<path/to/file.yaml>`: <plain-English change plus exact field delta>
- <Optional: note what was intentionally left untouched, e.g., legacy Ingress kept running for dual-run>

## Risk, blast radius, and rollback

- **Risk:** <Match the actual risk label including Critical or Unknown. Explain the reason.>
- **Runtime impact:** <No pod restarts expected (`in-place`) / Rolling pod restart (`drain`) / Node VM rebuild (`node-recreate`) / Replacement risk or immutable edit rejected (`forces-new`)>
- **Estimated savings:** <Omit unless cost change; show `~$X.XX/mo` modeled (`modeled_monthly_usd`), `$0.00/mo` verified (`verified_monthly_usd`) until confirmed after merge>
- **How to undo:** <Concrete rollback, remaining effects and how to confirm recovery.>

<details>
<summary>Proposal checks (<passed>/<total> passed, not rollout verification)</summary>

- **Verdict:** `<pass|fail|unknown>` (`risk.level`: `<level>`, `disruption`: `<disruption>`)
- **Agent eligibility:** <Recorded value or unknown. This does not control repository automation.>
- **Checks:** <1-line bullets with plain label + invariant token in parentheses>
- **Capability pack:** `<pack>` (`<criteria_revision>`)

</details>
```

### Template B1: Issue (Advisory, Finding, Fleet Campaign, or Migration Discovery)

**Title:**

- Advisory: `<Plain-English problem or action> on <target or N clusters> (<urgency or $/mo>)`
- Migration: `Migration readiness: <N> legacy <source> ready for <target> review`

```markdown
<!-- kube-agents-finding:<pack>:<fingerprint> -->

<One observed fact and immediate decision, in 1-2 sentences.>

## What to do next

- [ ] **<Owner/Team>:** <first decision, target and deadline if known>
- [ ] **<Owner/Team>:** <next step and stop condition>

**Status:** <Needs review / Action needed by YYYY-MM-DD / Informational> | **Severity:** <Critical / Warning / Info> | **Owner:** <@team or Unassigned (platform triage)> | **PR opened:** <Link the actual draft or state why none was opened>

## Why this matters

- **What we found:** <plain-English description with exact numbers/dates>
- **If left unfixed:** <concrete consequence>

## Affected items

<For >10 targets, summarize totals by cohort/environment and list at most the top 10 here; put up to 50 additional rows inside `<details>`.>

| Target              | Status                            | Current -> Needed       | Next action    |
| ------------------- | --------------------------------- | ----------------------- | -------------- |
| `<cluster/ns/name>` | `<plain label>` (`<exact token>`) | `<before>` -> `<after>` | <short phrase> |

## Risk and rollback

- **Current state:** <Separate read-only observations, draft proposals and deployed changes.>
- **When you fix it:** <Scope, rollback prerequisites and irreversible steps.>

## How to verify after fixing

<Single fenced read-only command block with real identifiers and expected healthy output.>

<details>
<summary>Technical details, receipts, and metadata</summary>

- **Check:** `<Pack Title>` (`<pack>`, revision `<rev>`)
- **Run ID:** `<run_id>` | **Data source:** <live cluster / workspace file>
- **Commands run:** <Actual command and recorded result. Omit unavailable metadata; identify gaps.>

</details>
```

### Template B2: Issue (Blameless Postmortem)

**Title:** `Postmortem: <plain-English symptom/alert> on <cluster/namespace/workload or N clusters> (<YYYY-MM-DD>)`

Never duplicate the title as `# Postmortem: ...`. Put the summary, impact, and action items first; collapse the metadata table and receipt index at the bottom. Never substitute `received_at` for an unknown resolution timestamp when computing TTR.

```markdown
<!-- kube-agents-finding:blameless-postmortem:<fingerprint> -->

<1-2 plain-English sentences: what happened, when it started/ended, what broke, and how it recovered. Mark missing fields as unknown.>

**Status:** Draft - Pending owner review | **Severity:** `<severity>` | **Owner:** `<@team or TBD (unassigned team)>` | **Duration:** `<exact or unknown (resolution timestamp not recorded)>`

## Executive Summary & Impact

- **User/service impact:** <plain-English impact, or `unknown (not recorded in receipts)`>
- **Scope:** <cluster(s), namespace, workload>
- **Cost impact (if recorded):** Estimated (`modeled_monthly_usd`): `<value or unknown>` | Realized (`verified_monthly_usd`): `<value or unknown>`

## Action Items

- [ ] **[Detect]** <concrete system/alerting fix> - Owner: `<team>`
- [ ] **[Prevent]** <concrete guardrail/CI check fix> - Owner: `<team>`
- [ ] **[Mitigate]** <concrete runbook/automation fix> - Owner: `<team>`

## Root Cause

- **Primary cause:** <systemic cause with inline citation, or unknown; label hypotheses>
- **Where it failed:** <plain-English layer and plane>
- **Ruled out:** <1-line bullets of healthy sibling layers with citations>

## Contributing Factors

- <System, tooling, or guardrail gap - zero personal blame>

## Timeline (UTC)

| Time (UTC) | What happened         | Source                           |
| ---------- | --------------------- | -------------------------------- |
| `<ISO>`    | <plain-English event> | `[signal:<id>]` / `[receipt #0]` |

## Next Steps for Owner Review

- [ ] Fill in any `unknown` timestamps, user impact, or unassigned team owners
- [ ] Link follow-up PRs or tickets to the action items above and change status to `Final`

<details>
<summary>Incident metadata and receipt index</summary>

<Metadata table (Signal ID, Run ID, Packet SHA-256, Snapshot ID, Criteria Revision, Date UTC, TTD / TTM / TTR) plus receipt SHA-256 table and evidence gaps.>

</details>
```

### Template C: PR Review Comment (`vcs.py proposal comment`)

Always put the two HTML markers on lines 1-2. On a clean `PASS` PR, keep the visible body to ~6-8 lines plus one collapsed `<details>` block. On `FAIL` or `UNKNOWN`, put **What to fix before merging** immediately above the fold (before the full checks table), and use fenced `diff` blocks with exact file paths (never `suggestion` blocks).

```markdown
<!-- kube-agents-pr-gate:<head_sha_12> -->
<!-- kube-agents-pr-verdict:<PASS|FAIL|UNKNOWN> -->

## PR Check: <Passed | Blocked - N issue(s) to fix before merging | Could not verify - info needed>

<1 plain-English sentence summarizing the outcome and what the PR would do.>

- **Merge decision (Verdict):** `<PASS|FAIL|UNKNOWN>` - <plain-English action>
- **Runtime disruption:** <plain-English restart/rebuild impact> (`<in-place|drain|node-recreate|forces-new|unknown>`)
- **Risk level:** `<low|medium|high|critical|unknown>`

## What to fix before merging

<Omit on PASS. On FAIL/UNKNOWN, numbered items: what is wrong, exact file/field, why it matters in plain English, and exact fenced `diff` or command.>

## Blast Radius

- **If merged as-is:** <what the diff establishes; conditional runtime effects and evidence gaps>
- **How to undo:** <what reverting restores, remaining effects and how to verify; rotate any committed credential>

<details>
<summary>All checks and technical details (<counts>)</summary>

<Full check status table, commit SHA, auto-merge eligibility, internal risk codes, matched pack names, and commands run.>

</details>
```

### Template D: Chat Message (Web Console, Slack, Google Chat)

Keep under **2,000 characters** (hard max **3,500**). No `<details>`, no `<!-- ... -->`, no tables wider than 3 columns, no 64-character SHA-256 digests.

- **When a PR or issue was opened:** 1 bold headline sentence with the link and risk, followed by 3 concise bullets (`What's wrong`, `What the PR/issue does`, `What to do` naming owner + link).
- **When answering directly in chat:** Follow `SOUL.md` section 7 (`## What's wrong` or `## What we found`, `## Why`, `## What to do`), one short bullet per finding, plain English first with exact token in parentheses.
