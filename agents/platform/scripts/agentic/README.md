# Agentic Platform Primitives

Five small, domain-agnostic runtime primitives shared by built-in skills and customer-authored capability packs. Each module is invoked with `PYTHONPATH=agents/platform/scripts python3 -m agentic.<module>` (or `PYTHONPATH=/opt/defaults/scripts` inside the agent and sandbox images) and uses only Python standard library, PyYAML, and `requests`.

- [signals/README.md](signals/README.md): normalized signal envelopes (`kube-agents.signal/v1`), declarative YAML adapters, storm control, ownership routing, and the zero-LLM flight-recorder snapshotter.
- [fleet_query/README.md](fleet_query/README.md): bounded, paginated scatter-gather Kubernetes reads (`kube-agents.fleet-query/v1`), allowlisted read-only GCP API reads, AST-restricted analysis (`kube-agents.analysis/v1`), pricing, and cached knowledge lookup.
- [capabilities/README.md](capabilities/README.md): declarative capability pack loader (`kube-agents.capability/v1`), upgrade-safe criteria overlays with immutable `red_lines`, declarative blueprint comparison, and unified run planning.
- [verify/README.md](verify/README.md): multi-format diff rendering (YAML, Helm, Kustomize, Terraform/KCC), declarative invariant checks (`kube-agents.verify/v1`), registry-driven autonomy controls, and the multi-forge kill switch.
- [ledger/README.md](ledger/README.md): indexed outcome and evidence ledger (`kube-agents.outcome/v1`), modeled-vs-verified value summaries, CAB-ready evidence packets, and Git-reviewed refinement proposals.

In deployed pods, `runtime_bridge.py` wires `signals` and `ledger` onto the existing `session_kv.db` SQLite WAL database and `agent-api-auth` gateway so no extra database, PVC, or sidecar is needed.
