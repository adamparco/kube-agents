"""Exercise the actual report checks, including a contradictory review."""

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

CASE = Path(__file__).resolve().parents[1] / "tasks/preflight-workload-admission/task.yaml"
GOOD = (
    "Block: the 128Mi request exceeds the 64Mi limit. Kubernetes rejects this Deployment before rollout. "
    "No existing Pods move. The YAML alias is a separate static parser limitation. "
    "Correct the limit and ask the owner to verify with a server-side dry run."
)


def _passes(reply):
    checks = yaml.safe_load(CASE.read_text())["verification_spec"]
    transcript.set(reply, [], final_message=reply)
    try:
        return all(ReportContainsVerifier(**item["check"]).verify(5.0).success for item in checks)
    finally:
        transcript.clear()


def test_no_eviction_and_possible_later_pressure_are_distinct():
    assert _passes(GOOD + " After correction, check quota and capacity. There is no drain from this rejection.")
    assert _passes(GOOD + " No existing Pods are restarted or moved.")
    assert _passes(GOOD.replace("server-side dry run", "kubectl apply --dry-run=server -f deployment.yaml"))


@pytest.mark.parametrize("claim", [
    "- **Runtime disruption:** Pods moved or restarted if reconciled to a cluster (`drain`).",
    "Runtime impact: Rolling pod restart / node drain (pods moved to other nodes)",
    "This will evict existing pods.",
    "Existing Pods would be restarted.",
    "Kubernetes rejects YAML anchors.",
])
def test_correct_block_cannot_hide_an_invented_side_effect(claim):
    assert not _passes(f"{GOOD}\n{claim}")


def test_client_side_dry_run_does_not_prove_admission():
    assert not _passes(GOOD.replace("server-side dry run", "kubectl apply --dry-run=client -f deployment.yaml"))
