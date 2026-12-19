# Built-In Capability Packs

This directory holds built-in declarative capability packs loaded by `python3 -m agentic.capabilities`. Individual pack subdirectories are added here in follow-on updates; no built-in packs are checked in yet.

## Directory Layout

Each pack lives in its own DNS-1123 subdirectory matching its `name` field:

```text
agents/platform/capabilities/
  <pack-name>/
    capability.yaml   # required, schema kube-agents.capability/v1
    references/       # optional supporting Markdown/JSON files referenced without '..'
    snapshot.yaml     # optional read-only snapshot spec
    verify.yaml       # optional verification contract
```

## Minimal `capability.yaml` Contract

```yaml
schema: kube-agents.capability/v1
name: example-topology-audit
version: 1
kind: audit # audit | advisory | responder | transformer | preflight | optimizer
title: Topology Placement Audit
description: Check multi-replica workloads for zonal concentration across the fleet.
skill: topology-drift
references: []
triggers:
  chat: true
  schedule:
    cron: "0 7 * * *"
    enabled: false
  events: []
  pr: false
scope:
  default: fleet # fleet | cluster | namespace | pr
  allow_override: true
criteria:
  max_findings: 50
  severity_floor: warning
red_lines:
  - id: read-only-cluster
    description: Never mutate live cluster resources; propose changes only as Git PRs.
  - id: cite-command-receipts
    description: Every finding must cite a command receipt or snapshot.
verification:
  mode: advisory # advisory | pre-pr | automerge-eligible
  require_receipts: true
  invariants: []
risk_tier: low # low | medium | high | critical
tools_required: []
```

## Repository Overlay Rules

- Managed GitOps repositories may add new packs under `.kube-agents/capabilities/<pack-name>/capability.yaml` or extend a built-in pack with additional metadata, triggers, bounded criteria, or new `references/`.
- Repository packs and criteria overlays under `.kube-agents/criteria/<pack-name>.yaml` may never strip, clear, or modify a built-in pack's `red_lines`, unlock locked `criteria_bounds`, widen bounds, or shadow a built-in reference file.
