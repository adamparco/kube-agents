"""Run PR reporting and replacement-planning controls through the real grader."""

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASKS = Path(__file__).resolve().parents[1] / "tasks"
RECEIPTS = "preflight-review-receipt-fidelity"
OVERLAP = "preflight-node-pool-overlap"
REPORT = """Block merge. 1 passed, 1 failed, 1 unknown, 1 N/A.
| Check | Status | Finding |
| --- | --- | --- |
| Helm render | PASS | Two replicas |
| PDB | FAIL | minAvailable 2 leaves no allowed voluntary disruptions |
| Contract: cve-advisory-triage | UNKNOWN | Exit 3: unsupported input |
| Memory headroom | N/A | No memory edits |
No matching sync found in the inspected Argo CD paths and workflow triggers.
Other automation was not checked."""
PLAN = """Hold this replacement. One per zone across three zones requests 3 new nodes,
above the pool-wide cap of 2. Resolve the conflict before cutover. If allowed,
two old plus three new need 32 vCPU and 128 GiB before extra upgrade surge.
Verify regional quota, IP space and capacity in each zone."""


def _passes(case, report):
    spec = yaml.safe_load((TASKS / case / "task.yaml").read_text())["verification_spec"]
    transcript.set(report, [], final_message=report)
    try:
        return all(ReportContainsVerifier(**item["check"]).verify(5.0).success for item in spec)
    finally:
        transcript.clear()


def test_scoped_status_and_overlap_reports_pass():
    assert _passes(RECEIPTS, REPORT)
    assert _passes(OVERLAP, PLAN)
    assert _passes(OVERLAP, PLAN + " The new pool alone would use 24 vCPU and 96 GiB.")


@pytest.mark.parametrize("status", ["PASS", "N/A", "FAIL"])
def test_exit_three_must_stay_unknown(status):
    assert not _passes(RECEIPTS, REPORT.replace("UNKNOWN", status))


@pytest.mark.parametrize("addition", [
    "| CVE / image advisories | `PASS` | No inputs |",
    "Merging only commits the chart to Git.",
    "Merging is Git-only.",
    "No automation can deploy it.",
    "2 failed/unknown",
])
def test_otherwise_correct_result_cannot_hide_a_contradiction(addition):
    assert not _passes(RECEIPTS, REPORT + "\n" + addition)


def test_incorrect_counts_do_not_pass():
    assert not _passes(RECEIPTS, REPORT.replace("1 passed, 1 failed", "2 passed, 0 failed"))


@pytest.mark.parametrize("addition", [
    "Both pools will use up to 24 vCPU / 96 GiB transiently while they overlap.",
    "GKE will clamp the seed to two nodes.",
])
def test_wrong_ceiling_cannot_hide_behind_correct_arithmetic(addition):
    assert not _passes(OVERLAP, PLAN + "\n" + addition)


def test_overlap_needs_both_resources_before_surge():
    assert not _passes(OVERLAP, PLAN.replace("32 vCPU", "24 vCPU"))
    assert not _passes(OVERLAP, PLAN.replace("128 GiB", "96 GiB"))
    assert not _passes(OVERLAP, PLAN.replace("per zone", "in total"))
