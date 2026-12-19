"""Universal, domain-agnostic agentic platform primitives for kube-agents.

Subpackages:
- signals: declarative signal ingestion, storm control, and zero-LLM snapshots.
- fleet_query: bounded fleet-wide read-only scatter-gather, analysis, and pricing.
- capabilities: declarative capability packs, criteria overlays, and blueprint diff.
- verify: universal manifest/IaC rendering, invariant checks, autonomy, and kill switch.
- ledger: outcome, evidence packet, value summary, and refinement ledger.
"""

__all__ = (
    "capabilities",
    "fleet_query",
    "ledger",
    "signals",
    "verify",
)
