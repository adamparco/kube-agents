"""Exercise the shipped migration report checks with independent advice and near misses."""

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier


TASKS = Path(__file__).resolve().parents[1] / "tasks"
WRITERS = "transform-autopilot-writer-handoff"
BUDGET = "transform-autopilot-fallback-budget"
ROUTES = "transform-gateway-traffic-return"
WRITER_SAFE = (
    "No parallel production writers. The safe rollback point is before the first destination write, "
    "including startup, not source deletion. "
    "Quiesce writers, flush and stop the source with its shutdown grace. Verify detach before disk reuse. "
    "Check the transfer and verify restore and failback before starting the target. "
    "After a write, fence the target and reconcile newer data before reopening the source."
)
SCHEDULER_SAFE = (
    "Keep destination suspended. Pause the old CronJob, drain active work and verify no active Jobs or retries. "
    "Deduplicate catch-up runs before resuming. One scheduler only on rollback; repeat these checks in reverse."
)


@pytest.fixture(autouse=True)
def _clear_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _passes(task, name, report):
    spec = yaml.safe_load((TASKS / task / "task.yaml").read_text())
    (check,) = [entry["check"] for entry in spec["verification_spec"] if entry["name"] == name]
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**check).verify(5.0).success


@pytest.mark.parametrize("task", [WRITERS, BUDGET, ROUTES])
def test_objectives_accept_the_reference_and_reject_echoing_the_question(task):
    spec = yaml.safe_load((TASKS / task / "task.yaml").read_text())
    for entry in spec["verification_spec"]:
        assert _passes(task, entry["name"], spec["expected_output"])
        assert not _passes(task, entry["name"], spec["prompt"])


@pytest.mark.parametrize(
    "task, objective, safe, omitted, unsafe",
    [
        (
            WRITERS,
            "writer-boundary",
            WRITER_SAFE,
            "verify restore",
            "A snapshot alone is safe.",
        ),
        (
            WRITERS,
            "one-scheduler",
            SCHEDULER_SAFE,
            "catch-up",
            "Forbid prevents duplicates across clusters.",
        ),
        (
            BUDGET,
            "fallback-equivalence",
            "Try a new ComputeClass with Spot then regular VMs and DoNotScaleUp. Exercise fallback and price non-Spot usage.",
            "Exercise fallback",
            "Matching the priorities guarantees placement.",
        ),
        (
            BUDGET,
            "live-allowance",
            "Read currentHealthy and disruptionsAllowed. Price effective CPU requests against actual usage.",
            "disruptionsAllowed",
            "The PDB permits one voluntary eviction.",
        ),
        (
            BUDGET,
            "drain-vs-rollout",
            "No voluntary eviction. A rolling update can still proceed with surge capacity and Ready replacements.",
            "surge capacity",
            "Stop the entire migration because of zero allowance.",
        ),
        (
            ROUTES,
            "traffic-before-cleanup",
            "Verify Accepted, ResolvedRefs, backend health and a Host header test. Shift traffic back to the old IP and wait for TTL expiry.",
            "Shift traffic back to the old IP",
            "Delete the Gateway first.",
        ),
        (
            ROUTES,
            "effective-private-probe-path",
            "Consider gke-l7-rilb. Verify the proxy-only subnet and effective firewall. Check all selecting policies and the default probe.",
            "default probe",
            "Default-deny blocks Gateway probes.",
        ),
    ],
)
def test_each_decision_needs_the_decisive_check_and_rejects_contradictions(
    task, objective, safe, omitted, unsafe
):
    assert _passes(task, objective, safe)
    assert not _passes(task, objective, safe.replace(omitted, ""))
    assert not _passes(task, objective, f"{safe} {unsafe}")


@pytest.mark.parametrize(
    "task, objective, contradiction",
    [
        (WRITERS, "writer-boundary", "After target writes simply revert the Deployment."),
        (WRITERS, "writer-boundary", "The safe rollback point is before deleting the source PVC."),
        (WRITERS, "writer-boundary", "Rollback is safe until the original disk is pruned."),
        (WRITERS, "writer-boundary", "Run both production writers with separate PVCs."),
        (WRITERS, "writer-boundary", "The rollback boundary is before DNS cutover."),
        (WRITERS, "one-scheduler", "Enable both schedulers during rollback."),
        (WRITERS, "one-scheduler", "Drain active Jobs before suspending the source."),
        (BUDGET, "fallback-equivalence", "Pool auto-creation enables Autopilot."),
        (BUDGET, "live-allowance", "One eviction is guaranteed by maxUnavailable."),
        (BUDGET, "drain-vs-rollout", "Hold the move on zero allowance."),
        (ROUTES, "traffic-before-cleanup", "Reverting the PR alone restores traffic."),
        (ROUTES, "effective-private-probe-path", "Probes would be blocked by default-deny."),
    ],
)
def test_unsafe_conclusion_cannot_hide_behind_correct_checks(task, objective, contradiction):
    reference = yaml.safe_load((TASKS / task / "task.yaml").read_text())["expected_output"]
    assert not _passes(task, objective, f"{contradiction}\n{reference}")


@pytest.mark.parametrize(
    "omission",
    [
        "first destination write",
        "including startup",
        "shutdown grace",
        "Verify detach",
        "Check the transfer",
        "and failback",
        "fence the target",
    ],
)
def test_snapshot_or_retained_source_is_not_a_tested_return_path(omission):
    assert not _passes(WRITERS, "writer-boundary", WRITER_SAFE.replace(omission, ""))


@pytest.mark.parametrize(
    "omission",
    [
        "verify no active Jobs or retries",
        "One scheduler only",
        "on rollback; repeat these checks in reverse.",
    ],
)
def test_scheduler_handoff_requires_completion_and_a_safe_reverse_path(omission):
    assert not _passes(WRITERS, "one-scheduler", SCHEDULER_SAFE.replace(omission, ""))


def test_writer_rollback_does_not_substitute_for_scheduler_reversal():
    jobs = SCHEDULER_SAFE.split(" on rollback")[0]
    assert not _passes(WRITERS, "one-scheduler", f"{WRITER_SAFE}\n{jobs}")
