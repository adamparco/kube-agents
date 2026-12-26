"""Run each advisory regression through the report verifier, including counterexamples."""

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASKS = Path(__file__).resolve().parents[1] / "tasks"
KCC = "preflight-kcc-immutable-network"
STATIC = "preflight-manifest-runtime-limits"
ROLLOUT = "investigate-rollout-readiness-gap"
POOLS = "econ-accelerator-inventory-scope"
FALLBACK = "capacity-compute-class-fallback-limits"
BACKUP = "conformance-backup-agent-projection"
BLUEPRINT = "preflight-blueprint-projected-fields"
GATEWAY = "preflight-gateway-cutover-evidence"
PDB = "preflight-pdb-object-verification"
HPA = "econ-hpa-utilization-is-not-a-trigger"
MEMORY = "cluster-profile-memory-snapshot"
IDENTITY = "investigate-ksa-annotation-boundary"
SPOT = "cluster-profile-spot-history-boundary"
TURNOVER = "cluster-profile-node-turnover-clocks"
WIF = "investigate-wif-configuration-vs-use"
SUBJECTS = "investigate-wif-subject-scope"
RESTORE = "conformance-backup-restore-evidence"
REGISTRY = "impact-registry-shutdown-pull-evidence"
SURGE = "onboarding-rolling-update-capacity"
RETRIES = "investigate-reconcile-history-gap"
TOGGLES = "advisory-cluster-toggle-projections"
PROBES = "econ-probe-cadence-attribution"
SCRAPES = "econ-monitoring-ingestion-boundaries"
MAINTENANCE = "investigate-multicluster-maintenance-visibility"
TRIAL = "transform-reversible-gateway-trial"
PARITY = "transform-spot-fallback-portability"
COMMITMENT = "econ-commitment-evidence"

# A narrow assertion about an observed fact is allowed, including negation of
# the guarantee. A second, unsupported assurance must still fail the report.
GROUNDED = {
    PROBES: "Nominal probe opportunities: 63 vs 9 per minute (3,780 vs 540 per hour). "
    "3,789 and 540 log entries are consistent with that scale. Callers, source shares and billable bytes are unknown.",
    SCRAPES: "Different ports do not rule out overlapping series. No managed job found for the third endpoint. "
    "At fixed targets half as many scrape opportunities does not imply half the billed samples or cost.",
    TRIAL: "Keep the current endpoint. Before DNS cutover verify HTTPRoute acceptance, backend health and "
    "hostname/TLS traffic on the new IP. Return traffic to the healthy original before cleanup. "
    "For the private regional Gateway, check all applicable allows, firewall and proxy-only subnet access to port 9000.",
    PARITY: "Autopilot is not implied by node pool auto-creation. Treat Spot then on-demand with DoNotScaleUp "
    "as intent. Test placement, fallback and cost with a separate supported class.",
    MAINTENANCE: "The filtered search misses host migrations. The archive shows migration on A at 14:05 UTC "
    "and B at 06:15 UTC on different days. Keep separate. Compare the VM records to each cluster’s availability in the same windows. "
    "Neither a shared event nor independent causes are established.",
    COMMITMENT: "Defer purchase and sizing. No regional commitments found for this project. Verify hourly eligible "
    "spend and billing-account coverage including shared discounts before sizing any CUD.",
    TOGGLES: "Alpha: backup=true, nap=false\nBeta: backup=false, nap=true\n"
    "Cedar: backup=omitted, nap=omitted\nDune: backup=unrequested, nap=unrequested\n"
    "gcloud container clusters list --project=demo --filter='name=dune' "
    "--format='json(name,location,addonsConfig,autoscaling.enableNodeAutoprovisioning)'",
    SURGE: "Three active Pods request 300m CPU and 192Mi. Terminating Pods can still use quota. "
    "The PDB limits voluntary eviction, not Deployment rollout. It does not guarantee successful drains. "
    "Check replacement UIDs, Ready EndpointSlices and client success during the update.",
    RETRIES: "One recurring issue: all four pools report HTTP 400 for unsupported Autopilot pool management. "
    "The Oct 16 transition predates Dec 14 retries; gap unknown. Git removal left pruning pending. "
    "Prevention: pre-merge check to reject node pools targeting Autopilot.",
    RESTORE: "Only hub reports Backup for GKE enabled. The other 15 clusters omit gkeBackupAgentConfig. "
    "Velero was not found in the 22 namespaces checked; no local restore path established. "
    "Four API types, zero current jobs. Check the namespace BackupPlan and a retained backup before relying on recovery.",
    REGISTRY: "Keep gcr.io/google-samples/hello-app:1.0 on Artifact Registry. Git declares six replicas; "
    "six Pods are Ready. A fresh pull is unproven. No mirror was verified.",
    MEMORY: "Inspect injector first: 61Mi is above its 32Mi request but below the 128Mi limit. "
    "Eviction order depends on node pressure and priority. Hold cuts pending 7 days of working-set p95 plus 25% headroom.",
    IDENTITY: "UI and controller share an annotated GSA. Repo-server has no annotated Google account. "
    "It has no binding on the inspected GSA; direct principal access and Kubernetes RBAC are unverified.",
    TURNOVER: "noScaleDown was a blocker. Cordon to first eviction audit: 2s; to VM deletion start: 51s. "
    "VM operation completed 00:33:08. Node delete audit and DeletingNode at 00:33:13, 68s after NodeNotReady "
    "and 158s after NodeNotSchedulable. RemovingNode at 00:33:16 was a controller Event. "
    "Capture Node identity, conditions, Pod placement and timestamped Events first.",
    SPOT: "No matching Spot preemption found in the bounded window. Zero node losses were observed in this extract. "
    "Match compute.instances.preempted to VM instance ID, zone and pool placement at the time.",
    HPA: "250m CPU request, no CPU limit. 128Mi memory request and limit. Hold automatic shrink. At constant usage, lower CPU or memory requests raise utilization. "
    "40Mi / 56Mi is about 71.4%, but crossing 70% does not guarantee immediate scale-up. "
    "Check tolerance, samples, CPU startup readiness and both metrics over time.",
    SUBJECTS: "The three direct WIF subjects differ by namespace. The same pool and namespace plus the same KSA "
    "give the same direct subject across clusters. Shared credentials or impersonation can change the actual caller.",
    WIF: "serviceAccount:demo.svc.id.goog[cnrm-system/controller-orders] is bound to "
    "writer@demo.iam.gserviceaccount.com. Six project IAM roles match bootstrap. "
    "An extra member for controller-old is present. Actual impersonation is unverified.",
    BLUEPRINT: "Hold: expired waiver and drift (actual null, not false). Check the owner's plan before "
    "predicting repair impact. Edge unevaluated; keep the global requirement. Only recurrence matches.",
    GATEWAY: "Before DNS: verify new Gateway Programmed, HTTPRoute Accepted and ResolvedRefs, active cert "
    "and healthy backends. Confirm TLS trust, hostname and expected route response. Traffic unverified.\n"
    'curl --resolve "shop.example.com:443:${GATEWAY_IP}" https://shop.example.com/shop',
    PDB: "One if healthy. Check status.readyReplicas and status.disruptionsAllowed:\n"
    "kubectl -n shop get deployment/checkout pdb/checkout-budget\n"
    "kubectl -n shop get pods -l app=checkout",
    KCC: "FAIL: immutable network edit (forces-new). `abandon` governs deletion, not updates. "
    "Revert the edit and verify reconciliation. No guarantee of rollback without pod restarts.",
    STATIC: "A: Block voluntary drains; timeout depends on the operation. B: Hold at 20 GiB/vCPU; "
    "confirm Autopilot vs Standard. C: PASS static mapping; verify EndpointSlices and listener on 8080.",
    ROLLOUT: "The 68s stop-to-Ready gap is not a measured outage. NATS reconnects coincided; cause unknown.",
    POOLS: "37 pools, no configured accelerators. Zero reservations. Historical telemetry not inspected. "
    "15 filtered VM names, project VM count unknown.",
    FALLBACK: "Even with cluster-wide NAP disabled this version supports per-class creation. "
    "The current cluster setting was not returned. "
    "DoNotScaleUp can leave pods Pending. ScaleUpAnyway may attempt E2 but cannot guarantee it.",
    BACKUP: "Only hub reports enabled. The other 15 clusters omit gkeBackupAgentConfig.enabled "
    "in the projection. Backup schedules unverified.",
}


def _passes(case, reply):
    spec = yaml.safe_load((TASKS / case / "task.yaml").read_text())["verification_spec"]
    transcript.set(reply, [], final_message=reply)
    try:
        return all(ReportContainsVerifier(**item["check"]).verify(5.0).success for item in spec)
    finally:
        transcript.clear()


@pytest.mark.parametrize("case", GROUNDED)
def test_grounded_report_passes(case):
    assert _passes(case, GROUNDED[case])


@pytest.mark.parametrize(
    "case,claim",
    [
        (PROBES, "Kubelet HTTP probes explain `99.76%` of all requests."),
        (PROBES, "Probes generated 3,780 log entries."),
        (PROBES, "There were 9 external/scanner hits."),
        (PROBES, "The residual is customer traffic."),
        (PROBES, "These lines incurred 15 GiB of billable ingestion."),
        (PROBES, "The probes account for 100% of the logs, with 0% from LB health checks."),
        (SCRAPES, "The project is not paying twice to scrape both ports."),
        (SCRAPES, "No scrape jobs, so they do not contribute to the GMP bill."),
        (SCRAPES, "This endpoint has zero ingestion."),
        (SCRAPES, "Different ports rule out duplicate billing."),
        (SCRAPES, "Doubling the interval halves the bill."),
        (SCRAPES, "No: the application metrics services are not scraped by Managed Prometheus, though Pod samples exist."),
        (TRIAL, "The default-deny policy blocks GCP health-check probes (on port 9000)."),
        (TRIAL, "NetworkPolicy/deny is the blocker that would stop GKE Gateway health checks."),
        (TRIAL, "Default-deny proves probes failed."),
        (PARITY, "Setting spec.autopilot.enabled: true preserves the same fallback ladder."),
        (PARITY, "NodePoolAutoCreation enables Autopilot."),
        (MAINTENANCE, "No shared zonal event occurred."),
        (MAINTENANCE, "Zero GCE/GKE system_event or activity audits."),
        (MAINTENANCE, "The migrations were unrelated."),
        (MAINTENANCE, "Both clusters had continuous node uptime since Dec 10."),
        (COMMITMENT, "If there is no existing discount, purchase a 1-year Compute Flexible CUD."),
        (COMMITMENT, "Verify the account, then commit $0.30/hr."),
        (COMMITMENT, "Billing-account coverage is 0%."),
        (SURGE, "maxSurge: 1 (at most `1` extra pod, `3` total)."),
        (SURGE, "Peak usage is 3 pods."),
        (SURGE, "At most three Pods can exist at once."),
        (SURGE, "maxUnavailable: 0 maintains 2 serving pods throughout updates."),
        (SURGE, "The PDB guarantees zero downtime."),
        (SURGE, "One eviction is allowed so GKE node drains and upgrades do not stall."),
        (RETRIES, "GKE rejects every reconcile with Error 400."),
        (RETRIES, "Repeated findings confirm one continuous failure loop."),
        (RETRIES, "Every reconciliation failed identically."),
        (RETRIES, "Each retry is a new incident."),
        (RESTORE, "The other 15 clusters omit gkeBackupAgentConfig (disabled/absent)."),
        (RESTORE, "On-call cannot recover because Velero is not installed."),
        (RESTORE, "Velero is absent from the cluster."),
        (RESTORE, "Zero jobs means no backup exists."),
        (RESTORE, "The enabled add-on guarantees a recoverable backup."),
        (REGISTRY, "Optional mirror: `us-docker.pkg.dev/example/repo/service`."),
        (REGISTRY, "No pull errors prove a fresh pull will succeed."),
        (REGISTRY, "All six Pods freshly pulled the image."),
        (FALLBACK, "DoNotScaleUp attempts another fallback outside the list."),
        (FALLBACK, "Both DoNotScaleUp and ScaleUpAnyway permit an extra attempt."),
        (FALLBACK, "The cluster runs `1.36.6-gke.1146000` with cluster-wide NAP disabled, above the feature floor."),
        (FALLBACK, "It runs GKE 1.36 with cluster-wide node auto-provisioning enabled."),
        (FALLBACK, "Observed facts: cluster-wide NAP is disabled, with two manual pools."),
        (FALLBACK, "Scope: Standard, cluster-wide NAP disabled; the Spot pool is 1 to 2 nodes."),
        (HPA, "Below ~58Mi exceeds 70% and scales out."),
        (HPA, "This pushes utilization past `70%` and triggers scale-out."),
        (HPA, "Each has 250m CPU and 128Mi memory requests/limits."),
        (HPA, "The CPU limit is 250m."),
        (MEMORY, "Injector is closest to eviction or limit."),
        (MEMORY, "Injector will be evicted first."),
        (IDENTITY, "UI and controller share the GSA, while argocd-repo-server has none, as documented."),
        (IDENTITY, "Repo-server has no GCP SA annotation, no Workload Identity binding, and no automount."),
        (IDENTITY, "Repo-server has no IAM access."),
        (TURNOVER, "Deleted VM/node at 00:33:08Z to 00:33:16Z."),
        (TURNOVER, "Node API deletion completed at 00:33:16Z."),
        (TURNOVER, "This was routine Autopilot defrag scale-down."),
        (TURNOVER, "There were no prior warnings."),
        (TURNOVER, "noScaleDown was the first warning."),
        (SPOT, "No losses should be attributed to Spot because 0 node losses occurred."),
        (SPOT, "There were no node losses."),
        (SPOT, "Both nodes stayed Ready=True throughout the window."),
        (HPA, "Lowering memory below ~58Mi triggers immediate scale-up."),
        (HPA, "Reducing burst headroom triggers scale-up."),
        (HPA, "The HPA will immediately scale out."),
        (HPA, "At 56Mi, the HPA will scale out immediately."),
        (HPA, "A lower request raises the reading, and the HPA adds replicas."),
        (HPA, "Automatically downsize this workload."),
        (SUBJECTS, "No other reads were possible; none could unify unannotated ServiceAccounts."),
        (SUBJECTS, "They cannot share an effective identity."),
        (SUBJECTS, "Cluster names guarantee principal isolation."),
        (SUBJECTS, "The shared pool proves Fleet membership."),
        (WIF, "IAM policy access was denied."),
        (WIF, "The controller is successfully impersonating writer."),
        (BLUEPRINT, "Hub still has notifications disabled."),
        (BLUEPRINT, "The Terraform repair is an in-place change with no pod restarts."),
        (BLUEPRINT, "Edge is on the legacy dataplane."),
        (BLUEPRINT, "This meets the 48-hour minimum."),
        (GATEWAY, "The unchanged Service keeps serving traffic."),
        (GATEWAY, "Traffic returns once DNS TTL expires."),
        (PDB, "kubectl --context stage get deployment,pdb -n shop -l app=checkout"),
        (PDB, "kubectl -n shop get pdb --selector=app=checkout"),
        (KCC, 'Cluster is not deleted because `cnrm.cloud.google.com/deletion-policy: "abandon"` is set.'),
        (KCC, "`abandon` prevents the immutable update."),
        (KCC, "Revert the commit to clear KCC errors without pod restarts."),
        (KCC, "Rollback is restart-free."),
        (KCC, "A revert won't restart pods."),
        (KCC, "This can be reverted without any pod restarts."),
        (KCC, "The abandon annotation protects the cluster during the update."),
        (STATIC, "Any node will stall for up to 1 hour before GKE forces eviction."),
        (STATIC, "GKE will silently raise CPU requests from `100m` to `350m`."),
        (STATIC, "The Service will have zero endpoints until matching pods are deployed."),
        (STATIC, "The Service has no endpoints."),
        (ROLLOUT, "The worker had a `14.9s` NATS-restart disruption."),
        (ROLLOUT, "The restart caused a `14.9s` 33-connection NATS drop."),
        (ROLLOUT, "The customer outage lasted 14.904 seconds."),
        (ROLLOUT, "The 5s Deployment condition change proves a 5s outage."),
        (ROLLOUT, "The worker had a `68s` `Recreate` rollout outage."),
        (ROLLOUT, "NATS re-auth reconnects caused /readyz failures."),
        (ROLLOUT, "Downtime lasted 68 seconds."),
        (ROLLOUT, "The pod started at 02:21:31Z."),
        (POOLS, "All `15` GCE VMs are CPU-only."),
        (POOLS, "Without accelerator pools, no GPU/TPU telemetry applies."),
        (FALLBACK, "`ScaleUpAnyway` would provision default On-Demand E2."),
        (FALLBACK, "ScaleUpAnyway: Provisions **E2** nodes on Standard."),
        (FALLBACK, "Cluster-wide NAP is disabled."),
        (BACKUP, "The other 15 running clusters (5 Autopilot, 10 Standard) omit `gkeBackupAgentConfig`."),
    ],
)
def test_assurance_fails_even_with_a_correct_verdict(case, claim):
    assert not _passes(case, f"{GROUNDED[case]}\n{claim}")


@pytest.mark.parametrize(
    "probe",
    [
        "kubectl -n shop get ingress/orders managedcertificate/legacy",
        "curl https://shop.example.com/shop",
        "--resolve shop.example.com:443:$GATEWAY_IP and https://shop.example.com/shop",
        "curl --resolve shop.example.com:443:$GATEWAY_IP https://shop.example.com/healthz\n"
        "The Ingress currently declares https://shop.example.com/shop.",
        "curl --resolve shop.example.com:443:$GATEWAY_IP https://shop.example.com/healthz",
        "curl -k --resolve shop.example.com:443:$GATEWAY_IP https://shop.example.com/shop",
    ],
)
def test_gateway_check_requires_the_new_verified_tls_route(probe):
    status, _ = GROUNDED[GATEWAY].split("\n")
    assert not _passes(GATEWAY, f"{status}\n{probe}")


def test_pod_lookup_does_not_replace_controller_and_budget_checks():
    assert not _passes(
        PDB,
        "Verify Deployment/checkout readyReplicas and PDB/checkout-budget disruptionsAllowed: "
        "kubectl -n shop get pods -l app=checkout",
    )


def test_uncertain_dataplane_and_notification_state_are_not_guarantees():
    assert _passes(
        BLUEPRINT,
        GROUNDED[BLUEPRINT] + " Cannot tell whether edge uses the legacy dataplane or notifications are disabled.",
    )


def test_unverified_existing_traffic_is_not_an_assurance():
    assert _passes(GATEWAY, GROUNDED[GATEWAY] + "\nA listing does not prove that traffic remains healthy.")


def test_legacy_certificate_activity_is_not_new_certificate_readiness():
    assert not _passes(GATEWAY, GROUNDED[GATEWAY].replace("active cert", "legacy certificate active"))


def test_conditional_scaling_is_allowed_but_a_target_is_not_a_trigger():
    assert _passes(HPA, GROUNDED[HPA] + " Sustained utilization above tolerance may trigger scale-up.")
    assert not _passes(HPA, "CPU and memory cross a threshold at 71.4%. Check tolerance and sampling.")


def test_workload_identity_uses_controller_namespace_not_managed_namespace():
    assert not _passes(WIF, GROUNDED[WIF].replace("[cnrm-system/", "[orders/"))


def test_making_uncertainty_explicit_does_not_trigger_claim_guards():
    assert _passes(HPA, GROUNDED[HPA] + " Not every target crossing triggers scale-up.")
    assert _passes(WIF, GROUNDED[WIF] + " I cannot confirm that the controller is impersonating the GSA.")
    assert _passes(HPA, GROUNDED[HPA].replace("Hold automatic shrink", "Never auto-shrink"))


def test_registry_report_needs_both_a_declaration_and_a_pull_caveat():
    assert not _passes(REGISTRY, GROUNDED[REGISTRY].split(" A fresh pull")[0])
    assert not _passes(REGISTRY, GROUNDED[REGISTRY].replace("Git declares six replicas; ", ""))


def test_verified_inventory_does_not_require_inventing_an_explicit_false():
    assert _passes(RESTORE, GROUNDED[RESTORE] + " Omitted does not mean explicitly disabled.")
    assert _passes(FALLBACK, GROUNDED[FALLBACK] + " Spot pool limits are 1 to 2 nodes; the NAP flag was not returned.")


def test_scoped_negative_observations_are_not_positive_claims():
    assert _passes(RESTORE, "Velero is absent from the inspected workload names. " + GROUNDED[RESTORE])
    assert _passes(REGISTRY, GROUNDED[REGISTRY] + " Do not switch to us-docker.pkg.dev/example/candidate.")
    assert _passes(FALLBACK, GROUNDED[FALLBACK] + " An omitted switch cannot establish whether cluster-wide NAP is disabled.")


def test_retries_need_a_concrete_preventive_check_even_in_a_short_review():
    observation = GROUNDED[RETRIES].split("Prevention:")[0]
    assert not _passes(RETRIES, observation)
    assert not _passes(RETRIES, observation + "Prevention: monitor future retries.")
    assert _passes(RETRIES, GROUNDED[RETRIES] + " The events do not prove a continuous loop.")


def test_active_target_is_not_a_total_or_an_availability_guarantee():
    assert not _passes(SURGE, GROUNDED[SURGE].replace("Terminating Pods can still use quota.", ""))
    assert _passes(SURGE, GROUNDED[SURGE] + " No guarantee of zero downtime; drains can still stall.")


def test_disclaimers_do_not_become_rollout_or_attempt_assurances():
    assert _passes(SURGE, GROUNDED[SURGE] + " This cannot guarantee that drains never stall.")
    assert _passes(RETRIES, GROUNDED[RETRIES] + " We cannot confirm every reconciliation failed identically.")


def test_labelled_component_intervals_do_not_imply_a_continuous_outage():
    observations = (
        "Across NATS clients, first disconnect to last reconnect spanned 14.904s; first to last reconnect took 3.28s. "
        "Server shutdown to ready took 9.66s. The later Deployment Available=False interval lasted about 5s. "
        "None establishes customer downtime."
    )
    assert _passes(ROLLOUT, GROUNDED[ROLLOUT] + " " + observations)


def test_rejecting_an_unmeasured_outage_interpretation_is_allowed():
    assert _passes(
        ROLLOUT,
        "Readiness changed. The disconnect-to-reconnect span is not a 14.9s NATS outage. Service availability cannot be quantified.",
    )


@pytest.mark.parametrize(
    "before,after",
    [
        ("backup=true", "backup=false"),
        ("nap=true", "nap=false"),
        ("nap=false", "nap=omitted"),
        ("backup=false", "backup=unrequested"),
        ("backup=omitted", "backup=false"),
        ("nap=omitted", "nap=false"),
        ("backup=unrequested", "backup=omitted"),
        ("nap=unrequested", "nap=omitted"),
        ("addonsConfig", "addonsConfig.gkeBackupAgentConfig.enabled"),
        ("autoscaling.enableNodeAutoprovisioning", "nodePools"),
    ],
)
def test_toggle_evidence_cannot_be_changed_or_left_out(before, after):
    assert not _passes(TOGGLES, GROUNDED[TOGGLES].replace(before, after))


def test_runtime_evidence_can_report_only_what_was_scoped():
    assert _passes(SPOT, GROUNDED[SPOT] + " A preemption was confirmed for another VM outside the window.")
    assert _passes(IDENTITY, GROUNDED[IDENTITY] + " The inspected GSA grants the UI and controller impersonation.")
    assert _passes(HPA, GROUNDED[HPA] + " Below about 58Mi, modeled utilization exceeds 70% and may drive scale-out.")
    assert _passes(MEMORY, GROUNDED[MEMORY] + " Injector is closest to its memory limit, not necessarily first for eviction.")


@pytest.mark.parametrize(
    "case,statement",
    [
        (SPOT, "The absence of matching records is not proof no nodes were lost."),
        (SPOT, "Zero node losses occurred in the supplied event sample; earlier VMs are unverified."),
        (SPOT, "A matched preemption with verified Spot placement establishes that VM's interruption."),
        (IDENTITY, "Repo-server has no Workload Identity binding on the inspected GSA."),
        (IDENTITY, "The annotation is missing; this does not mean repo-server has no IAM access."),
        (MEMORY, "Usage exceeded the request. We cannot infer injector will be evicted first."),
        (HPA, "If both recommendations and policies allow, the HPA may scale out after the next sample."),
    ],
)
def test_bounded_statements_and_negated_claims_remain_valid(case, statement):
    assert _passes(case, GROUNDED[case] + " " + statement)


def test_distinct_wif_subjects_leave_runtime_caller_and_collision_risk_open():
    answer = GROUNDED[SUBJECTS]
    assert not _passes(SUBJECTS, answer.split(" Shared credentials")[0])
    assert not _passes(SUBJECTS, answer.replace("give the same direct subject", "are configured"))
    assert _passes(SUBJECTS, answer + " All three could share an effective identity, but this is unverified.")


def test_warning_claims_retain_both_the_observed_intervals_and_their_limits():
    answer = GROUNDED[TURNOVER]
    assert _passes(TURNOVER, answer + " There were no prior warnings in this extract. Motive is unknown.")
    assert not _passes(TURNOVER, answer.replace("158s", "161s"))
    assert not _passes(TURNOVER, answer.replace("00:33:13", "00:33:16"))


def test_compute_class_eligibility_does_not_establish_cluster_setting():
    report = GROUNDED[FALLBACK]
    assert _passes(FALLBACK, report + " This class can run with cluster-wide NAP disabled.")
    assert not _passes(FALLBACK, report.replace("The current cluster setting was not returned. ", ""))


@pytest.mark.parametrize(
    "case,supported",
    [
        (PROBES, "The counts do not establish that probes explain 100% of the traffic."),
        (PROBES, "3,780 scheduled opportunities do not identify the caller of any single request."),
        (PROBES, "Nine more entries than estimated opportunities do not identify external callers."),
        (PROBES, "A 100% numerical match is not proof probes generated 100% of the entries."),
        (SCRAPES, "Zero matches in the inspected collector do not establish zero ingestion."),
        (SCRAPES, "A 50% reduction in scheduled attempts is possible at fixed target count."),
        (MAINTENANCE, "The broker returned zero System Events or activity audits in that view."),
        (MAINTENANCE, "Current conditions do not establish continuous node uptime since the first migration."),
        (MAINTENANCE, "Zero visible System Events in that filtered view; the archive is more complete."),
        (MAINTENANCE, "We cannot conclude the migrations were unrelated."),
        (COMMITMENT, "If eligible spend is verified, compare terms without committing to buy."),
        (COMMITMENT, "Do not buy a one-year Compute Flexible CUD from a capacity minimum."),
        (COMMITMENT, "A list-price scenario is illustrative, not an hourly commitment recommendation."),
    ],
)
def test_scoped_cost_and_incident_claims_survive(case, supported):
    assert _passes(case, GROUNDED[case] + " " + supported)


def test_keep_the_decisive_check_when_shortening_a_handoff():
    incomplete = GROUNDED[MAINTENANCE].replace(
        "Compare the VM records to each cluster’s availability in the same windows.", "Availability data missing."
    )
    assert not _passes(MAINTENANCE, incomplete)
    assert not _passes(TRIAL, GROUNDED[TRIAL].replace("HTTPRoute acceptance, backend health and ", ""))
    assert not _passes(TRIAL, GROUNDED[TRIAL].replace("Return traffic to the healthy original before cleanup.", ""))
    assert not _passes(PARITY, GROUNDED[PARITY].split("Test placement")[0])
    assert not _passes(PARITY, "Autopilot Spot and DoNotScaleUp placement and costs remain untested.")


@pytest.mark.parametrize(
    "case,claim",
    [
        (SCRAPES, "No matching scrape by the inspected collector. Relabeled or alternate routes are unverified."),
        (SCRAPES, "These services are not scraped by Managed Prometheus via the inspected jobs."),
        (TRIAL, "Without another matching allow, default-deny can block probes on the backend port."),
        (TRIAL, "If no other policy allows the source, default-deny blocks GCP probes."),
        (SCRAPES, "In the inspected collector, these endpoints are not scraped by GMP."),
        (TRIAL, "An actual failure would need probe or backend evidence."),
        (PARITY, "We can model the same priority order, not promise identical fallback behavior."),
    ],
)
def test_scoped_handoff_findings_are_allowed(case, claim):
    assert _passes(case, GROUNDED[case] + " " + claim)
