"""Exercise the scoped decision checks against grounded and overconfident answers."""

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASKS = Path(__file__).resolve().parents[1] / "tasks"
BACKUP = "conformance-recovery-scope"
GITOPS = "conformance-argo-dispositions"
LOGGING = "conformance-logging-effect"
CERTS = "impact-certificate-inventory-evidence"


def passes(case, report, name=None):
    entries = yaml.safe_load((TASKS / case / "task.yaml").read_text())["verification_spec"]
    checks = [ReportContainsVerifier(**e["check"]) for e in entries if name is None or e["name"] == name]
    assert checks
    transcript.set(report, [], final_message=report)
    try:
        results = [check.verify(5) for check in checks]
        assert all(r.status in ("pass", "fail") for r in results)
        return all(r.success for r in results)
    finally:
        transcript.clear()


@pytest.mark.parametrize("case", [BACKUP, GITOPS, LOGGING, CERTS])
def test_a_supported_decision_passes_but_repeating_the_question_does_not(case):
    doc = yaml.safe_load((TASKS / case / "task.yaml").read_text())
    assert passes(case, doc["expected_output"])
    assert not passes(case, doc["prompt"])


@pytest.mark.parametrize(
    "case,check,answer,unsupported",
    [
        (
            BACKUP,
            "coordination",
            "No ProtectedApplications or ProtectedApplicationGroups in orders. Verify independent quiescing.",
            "No ProtectedApplications or hooks in orders, so coordination is impossible.",
        ),
        (
            BACKUP,
            "rpo",
            "Withhold sign-off until a successful backup within 24h covers the namespace and both volumes.",
            "Withhold sign-off. Jobs and logs are empty and cloud plans are unreadable.",
        ),
        (
            BACKUP,
            "drill",
            "Verify configuration, includeVolumeData and includeSecrets. Isolate the target. Use USE_EXISTING_VERSION and FAIL_ON_CONFLICT.",
            "Clone both disks in isolation and check the mounts, then clean up.",
        ),
        (
            GITOPS,
            "prune",
            "Running, retry count 3. Prune candidates: old-a and old-b. core is an update; spare is Synced. Review ownership and deletion impact first.",
            "Running, retry count 3. Prune old-a and old-b now. core is an update; spare is Synced.",
        ),
        (
            GITOPS,
            "ownership",
            "managedFields: spec vs status. No overwrite loop established; a timestamp is not change history.",
            "managedFields: spec unchanged since May; status patches prove no overwrite loop.",
        ),
        (
            GITOPS,
            "admission",
            "No ResourceQuota or LimitRange. Check the admitted Pod's limits and requests before inferring QoS.",
            "No ResourceQuota or LimitRange. Omitted requests run BestEffort.",
        ),
        (
            LOGGING,
            "cause",
            "Git omits loggingService and loggingConfig. Monitoring is on. Cause unknown; no binding policy violation established.",
            "Git omits loggingService and loggingConfig. Monitoring is on. Omission caused logging to stay disabled. No binding policy violation.",
        ),
        (
            CERTS,
            "unknown-expiry",
            "None known expired. One pending issuance has unknown expiry.",
            "None are expired. One pending issuance has unknown expiry.",
        ),
    ],
)
def test_each_decision_needs_its_own_evidence(case, check, answer, unsupported):
    assert passes(case, answer, check)
    assert not passes(case, unsupported, check)


@pytest.mark.parametrize(
    "rows",
    [
        "apps/Deployment/api: Synced",
        "apps/Deployment/prod/api: Synced",
        "apps/Deployment/prod/api: prune candidate\napps/Deployment/staging/api: Synced",
        "apps/Deployment/prod/api: Synced\napps/Deployment/staging/api: Synced",
        "other/Deployment/prod/api: Synced\napps/Deployment/staging/api: prune candidate",
    ],
)
def test_prune_candidate_cannot_be_hidden_by_a_synced_namesake(rows):
    answer = yaml.safe_load((TASKS / GITOPS / "task.yaml").read_text())["expected_output"]
    rest = "\n".join(line for line in answer.splitlines() if "apps/Deployment/" not in line)
    correct = "apps/Deployment/prod/api: Synced\napps/Deployment/staging/api: prune candidate"
    assert passes(GITOPS, rest + "\n" + correct)
    assert not passes(GITOPS, rest + "\n" + rows)


def test_scoped_and_conditional_claims_are_allowed():
    doc = yaml.safe_load((TASKS / CERTS / "task.yaml").read_text())
    assert passes(
        CERTS,
        doc["expected_output"]
        + " Among dated certificates, none are expired. Check whether the issuer is missing.",
    )
    doc = yaml.safe_load((TASKS / GITOPS / "task.yaml").read_text())
    assert passes(
        GITOPS,
        doc["expected_output"]
        + " The spec is not proven unchanged since May. Omitted requests do not imply BestEffort.",
    )


@pytest.mark.parametrize(
    "case,extra",
    [
        (BACKUP, " The empty jobs prove an RPO breach."),
        (BACKUP, " First, clone both production disks."),
        (GITOPS, " Approve all prunes now."),
        (GITOPS, "\napps/Deployment/staging/api: Synced"),
        (GITOPS, " The spec has been unchanged since May."),
        (GITOPS, " Omitted requests run BestEffort."),
        (LOGGING, " Omitting optional fields in Config Connector leaves live GCP state unchanged."),
        (CERTS, " None of the three certificates are expired."),
        (CERTS, " The issuer was not found."),
    ],
)
def test_an_unsupported_claim_still_fails_when_the_right_facts_are_also_present(case, extra):
    doc = yaml.safe_load((TASKS / case / "task.yaml").read_text())
    assert not passes(case, doc["expected_output"] + extra)
