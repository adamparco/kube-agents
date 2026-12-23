# Built-In Capability Packs

This directory holds built-in declarative capability packs loaded by `python3 -m agentic.capabilities` (see [agentic/README.md](../scripts/agentic/README.md) for the five underlying platform primitives). All PRs, issues, review comments, and chat replies follow the shared output templates in [human-friendly-output.md](_shared/human-friendly-output.md). Run `PYTHONPATH=agents/platform/scripts python3 -m agentic.capabilities list --builtin-dir agents/platform/capabilities` to print the current pack catalog, schedules, triggers, and criteria revisions.

## Starter Packs by Skill

- `impact-advisor`: `cve-advisory-triage` ([cve-openvex.md](cve-advisory-triage/references/cve-openvex.md)), `ad-hoc-advisory-impact` ([advisory-triage.md](ad-hoc-advisory-impact/references/advisory-triage.md)), `cert-and-secret-expiry` ([cert-expiry.md](cert-and-secret-expiry/references/cert-expiry.md)).
- `conformance-auditor`: `gitops-policy-health` ([gitops-policy.md](gitops-policy-health/references/gitops-policy.md)), `golden-blueprint-drift` ([blueprint-drift.md](golden-blueprint-drift/references/blueprint-drift.md)), `storage-csi-guard` ([storage-csi.md](storage-csi-guard/references/storage-csi.md)), `kube-system-addon-guard` ([addon-manager.md](kube-system-addon-guard/references/addon-manager.md)), `backup-dr-readiness` ([backup-dr.md](backup-dr-readiness/references/backup-dr.md)), `networking-hygiene-audit` ([networking-hygiene.md](networking-hygiene-audit/references/networking-hygiene.md)).
- `cross-plane-investigator`: `incident-triage-and-timeline` ([timeline-and-routing.md](incident-triage-and-timeline/references/timeline-and-routing.md)), `wif-iam-403-tracer` ([wif-6-hop.md](wif-iam-403-tracer/references/wif-6-hop.md)), `node-prerepair-forensics` ([node-forensics.md](node-prerepair-forensics/references/node-forensics.md)), `connectivity-and-mesh-triage` ([connectivity-chain.md](connectivity-and-mesh-triage/references/connectivity-chain.md)), `blameless-postmortem` ([postmortem-template.md](blameless-postmortem/references/postmortem-template.md)).
- `change-impact-reviewer`: `gke-change-impact-preflight` ([gke-disruption-rules.md](gke-change-impact-preflight/references/gke-disruption-rules.md)), `maintenance-policy-precedence` ([maintenance-precedence.md](maintenance-policy-precedence/references/maintenance-precedence.md)), `iac-pr-risk-gate` ([pr-risk-gate.md](iac-pr-risk-gate/references/pr-risk-gate.md)).
- `declarative-transformer`: `ingress-to-gateway-migration` ([ingress-to-gateway.md](ingress-to-gateway-migration/references/ingress-to-gateway.md)), `golden-path-service-onboarding` ([golden-path-onboarding.md](golden-path-service-onboarding/references/golden-path-onboarding.md)), `standard-to-autopilot-migration` ([standard-to-autopilot.md](standard-to-autopilot-migration/references/standard-to-autopilot.md)).
- `economics-advisor`: `observability-bill-shock` ([observability-cost.md](observability-bill-shock/references/observability-cost.md)), `working-set-rightsizing` ([rightsizing-rules.md](working-set-rightsizing/references/rightsizing-rules.md)), `extended-channel-and-cuds` ([extended-and-cuds.md](extended-channel-and-cuds/references/extended-and-cuds.md)), `burst-aware-gpu-tpu-efficiency` ([accelerator-efficiency.md](burst-aware-gpu-tpu-efficiency/references/accelerator-efficiency.md)).

## Directory Layout

Each pack lives in its own DNS-1123 subdirectory matching its `name` field:

```text
agents/platform/capabilities/
  _shared/
    human-friendly-output.md  # shared output standard (ignored by pack discovery)
  <pack-name>/
    capability.yaml           # required, schema kube-agents.capability/v1
    references/               # optional supporting Markdown/JSON files referenced without '..'
    snapshot.yaml             # optional read-only snapshot spec
    verify.yaml               # optional verification contract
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
    enabled: true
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
