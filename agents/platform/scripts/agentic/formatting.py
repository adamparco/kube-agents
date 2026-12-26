"""Stdlib-only UX formatting helpers and Markdown linter for kube-agents.

Provides a single source of truth for translating internal risk classifier
codes, verification invariant names, runtime disruption values, fix recipes,
pricing sources, refinement triggers, and capability pack slugs into plain
English, plus helpers for GFM ``<details>`` blocks, machine-parsed HTML
comment markers, and deterministic linting across the four user-facing
surfaces (``pr``, ``issue``, ``pr_comment``, and ``chat``).

CLI usage::

    python3 -m agentic.formatting lint --surface pr_comment comment.md
    python3 -m agentic.formatting lint --surface pr --title "..." body.md
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

__all__ = (
    "CAPABILITY_TITLES",
    "DISRUPTION_LABELS",
    "INVARIANT_LABELS",
    "PRICING_SOURCE_LABELS",
    "RECIPE_SUMMARIES",
    "REFINEMENT_TRIGGER_LABELS",
    "RISK_CODE_LABELS",
    "format_disruption",
    "format_finding_marker",
    "format_invariant_label",
    "format_pr_gate_markers",
    "format_refinement_trigger",
    "format_risk_reason",
    "friendly_capability_name",
    "lint_markdown",
    "require_reviewable_finding",
    "main",
    "render_details",
    "strip_code_fences",
    "strip_details_blocks",
    "strip_html_comments",
)

# Maps risk_classifier reason codes to (short plain-English label, why it matters).
RISK_CODE_LABELS: dict[str, tuple[str, str]] = {
    "HOST_NAMESPACE_ACCESS": (
        "Shares host VM namespace",
        "Lets a container share the host VM network, process list, or shared "
        "memory instead of staying isolated; blocked on GKE Autopilot.",
    ),
    "PRIVILEGED_CONTAINER": (
        "Privileged container",
        "Gives a container near-full root access to the underlying host VM.",
    ),
    "NODE_ROOTKIT_POSTURE": (
        "Host-takeover posture",
        "Combines privileged or host-level settings that allow full control "
        "over the host node.",
    ),
    "HOST_PATH_MOUNT": (
        "Host directory mount",
        "Mounts a folder directly from the host VM into a container, exposing "
        "node files.",
    ),
    "PV_HOST_PATH_MOUNT": (
        "Host-path persistent volume",
        "Binds a persistent volume directly to a local folder on a host node.",
    ),
    "HOST_PORT_BINDING": (
        "Host port binding",
        "Binds directly to a port on the host VM, risking port conflicts and "
        "bypassing normal service isolation.",
    ),
    "SECRET_CHANGE": (
        "Secret resource modified",
        "Creates or updates a Kubernetes Secret; confirm no real credentials "
        "are stored in Git.",
    ),
    "SECRET_DELETED": (
        "Secret deleted",
        "Removes a Kubernetes Secret that running workloads or TLS endpoints "
        "may still depend on.",
    ),
    "PLAINTEXT_SECRET_LEAK": (
        "Plaintext secret in Git",
        "Contains a credential pattern in the diff that anyone with repository "
        "or Git history access can read.",
    ),
    "PLAINTEXT_SECRET_KEY_IN_CONFIGMAP": (
        "Possible secret in ConfigMap",
        "Adds a secret-like key to a ConfigMap instead of a Secret or Secret "
        "Manager.",
    ),
    "PLAINTEXT_SECRET_KEY_IN_ENV": (
        "Possible secret in environment variable",
        "Sets a secret-like plaintext environment variable directly in a "
        "workload manifest.",
    ),
    "SYSTEM_NAMESPACE_TARGET": (
        "Targets a system namespace",
        "Changes resources in a cluster-critical namespace such as kube-system, "
        "where errors can break cluster networking or DNS.",
    ),
    "CRITICAL_SYSTEM_NAMESPACE_DELETE": (
        "Deletes in a system namespace",
        "Removes resources inside a cluster-critical namespace such as "
        "kube-system.",
    ),
    "NEW_WORKLOAD": (
        "Adds a new workload",
        "Introduces a new Pod, Deployment, StatefulSet, DaemonSet, or Job to "
        "the cluster.",
    ),
    "UNPINNED_IMAGE_TAG": (
        "Unpinned container image tag",
        "Uses a mutable tag (such as latest) instead of a fixed version plus "
        "sha256 digest, so future restarts may pull different code.",
    ),
    "IMAGE_DIGEST_PIN_REMOVED": (
        "Removed image digest pin",
        "Drops an immutable sha256 image digest pin, making deployments less "
        "reproducible.",
    ),
    "CONFIGMAP_KEY_MODIFIED": (
        "ConfigMap value changed",
        "Updates an application configuration value stored in a ConfigMap.",
    ),
    "CONFIGMAP_KEY_REMOVED": (
        "ConfigMap key removed",
        "Deletes a configuration key that running workloads may still read at "
        "startup.",
    ),
    "UNSUPPORTED_TERRAFORM_FILE": (
        "Unverified Terraform change",
        "Changes a Terraform file that cannot be safely classified without a "
        "rendered plan or provider schema.",
    ),
    "TERRAFORM_GKE_FORCES_NEW": (
        "Terraform recreates GKE resource",
        "Changes an immutable GKE field in Terraform, destroying and recreating "
        "the cluster or node pool.",
    ),
    "TERRAFORM_GKE_NODE_RECREATE": (
        "Terraform rebuilds GKE nodes",
        "Replaces existing node VMs and wipes local temporary storage on those "
        "nodes.",
    ),
    "TERRAFORM_GKE_DRAIN": (
        "Terraform drains GKE nodes",
        "Moves running pods to other nodes during the update.",
    ),
    "TERRAFORM_GKE_IN_PLACE": (
        "Terraform updates GKE in place",
        "Applies without recreating nodes or draining running pods.",
    ),
    "CLOUD_ARMOR_POLICY_REMOVED": (
        "Cloud Armor policy removed",
        "Detaches a web application firewall policy from a backend service, "
        "reducing edge protection.",
    ),
    "CLOUD_INFRA_DELETED": (
        "Cloud infrastructure deleted",
        "Removes a managed Google Cloud resource, which can cause downtime or "
        "data loss.",
    ),
    "CLOUD_INFRA_CHANGE": (
        "Cloud infrastructure changed",
        "Modifies a managed Google Cloud resource.",
    ),
    "AGGRESSIVE_ROLLOUT_STRATEGY": (
        "Aggressive rollout settings",
        "Allows many pods to be unavailable at once during a rollout, "
        "increasing downtime risk.",
    ),
    "RECREATE_WORKLOAD_ROLLOUT": (
        "Recreate rollout strategy",
        "Stops all existing pods before starting new ones, causing downtime "
        "during every deploy.",
    ),
    "ROLLOUT_STRATEGY_MODIFIED": (
        "Rollout strategy changed",
        "Alters how pods are replaced during updates.",
    ),
    "RBAC_ESCALATION": (
        "RBAC permissions broadened",
        "Grants wider Kubernetes access permissions than before; confirm "
        "least-privilege scope.",
    ),
    "RBAC_CHANGE": (
        "RBAC permissions changed",
        "Modifies Kubernetes roles or bindings that control what users or "
        "workloads can access.",
    ),
    "CRITICAL_PRIVILEGED_RBAC": (
        "High-privilege RBAC binding",
        "Grants broad cluster-admin-level permissions that can control the "
        "entire cluster.",
    ),
    "RBAC_AGGREGATION_RULE": (
        "RBAC aggregation rule changed",
        "Changes a ClusterRole aggregation rule, which automatically combines "
        "permissions across roles.",
    ),
    "MISSING_RESOURCE_REQUESTS": (
        "Missing CPU or memory requests",
        "Leaves containers without resource requests, making scheduling "
        "unpredictable and eviction more likely under memory pressure.",
    ),
    "CONTAINER_RESOURCE_REMOVED": (
        "Removed container resource sizing",
        "Drops CPU or memory requests or limits, increasing eviction or "
        "noisy-neighbor risk.",
    ),
    "CONTAINER_RESOURCE_STEEP_REDUCTION": (
        "Steep CPU or memory reduction",
        "Sharply lowers container requests or limits, which can trigger "
        "throttling or OOMKilled restarts.",
    ),
    "CONTAINER_RESOURCE_LARGE_INCREASE": (
        "Large CPU or memory increase",
        "Significantly raises container requests or limits, increasing cluster "
        "capacity usage and cost.",
    ),
    "CONTAINER_RESOURCE_ADJUSTMENT": (
        "Container resource adjustment",
        "Changes CPU or memory requests or limits for a container.",
    ),
    "CRITICAL_CLOUD_IAM": (
        "High-privilege Cloud IAM change",
        "Grants or edits broad Google Cloud IAM permissions.",
    ),
    "CRITICAL_CLOUD_IAM_PUBLIC": (
        "Public Cloud IAM access",
        "Exposes a Google Cloud resource to allUsers or "
        "allAuthenticatedUsers.",
    ),
    "CRITICAL_NAMESPACE_DELETE": (
        "Namespace deleted",
        "Deletes an entire Kubernetes namespace and every workload inside it.",
    ),
    "CRITICAL_STATEFUL_OR_INFRA_DELETE": (
        "Stateful workload or infrastructure deleted",
        "Removes a stateful workload or core infrastructure resource.",
    ),
    "CRITICAL_CONTROL_PLANE_DELETE": (
        "Control-plane component deleted",
        "Removes a control-plane or cluster-critical object.",
    ),
    "CRITICAL_GOVERNANCE_OR_CI_FILE": (
        "Governance or CI workflow changed",
        "Edits a policy, governance, or CI workflow file that controls merge "
        "or deploy checks.",
    ),
    "KUBE_AGENTS_SELF_MODIFICATION": (
        "Agent self-modification",
        "Modifies kube-agents configuration or manifests; requires explicit "
        "human review.",
    ),
    "SUPPLY_CHAIN_BUILD_FILE": (
        "Build or dependency file changed",
        "Edits a Dockerfile or build definition that affects how artifacts are "
        "produced.",
    ),
    "PRODUCTION_ENVIRONMENT_ESCALATION": (
        "Production environment touched",
        "Applies to a production path or cluster, so human review is required.",
    ),
    "MULTI_CLUSTER_CHANGE": (
        "Multi-cluster change",
        "Affects more than one cluster in a single change.",
    ),
    "MULTI_CLUSTER_FLEET_CHANGE": (
        "Fleet-wide change",
        "Applies across a fleet of clusters; roll out in bounded waves.",
    ),
    "SECURITY_CONTEXT_LOOSENED": (
        "Security context loosened",
        "Relaxes container isolation settings such as running as non-root or "
        "dropping Linux capabilities.",
    ),
    "SECURITY_HARDENING_REMOVED": (
        "Security hardening removed",
        "Drops an existing container hardening control such as a read-only "
        "root filesystem or seccomp profile.",
    ),
    "POD_SECURITY_POSTURE_WIDENED": (
        "Pod security posture widened",
        "Allows additional privileges or kernel capabilities on the pod.",
    ),
    "POD_SECURITY_STANDARD_LOOSENED": (
        "Pod Security Standard loosened",
        "Relaxes a namespace Pod Security Admission enforcement level.",
    ),
    "LINUX_CAPABILITY_ADDED": (
        "Linux capability added",
        "Grants extra kernel capabilities to a container beyond the default "
        "minimal set.",
    ),
    "SERVICE_ACCOUNT_TOKEN_MOUNT": (
        "Service account token mounted",
        "Automatically mounts a Kubernetes API token into pods, widening blast "
        "radius if a container is compromised.",
    ),
    "PUBLIC_EXPOSURE_SERVICE": (
        "Service exposed publicly",
        "Exposes a Service externally, for example via LoadBalancer or "
        "NodePort.",
    ),
    "INGRESS_AUTH_REMOVED": (
        "Ingress authentication removed",
        "Removes an authentication requirement from an incoming HTTP route.",
    ),
    "INGRESS_SNIPPET_INJECTION": (
        "Ingress raw snippet added",
        "Adds an inline configuration snippet annotation that can inject "
        "arbitrary proxy directives.",
    ),
    "POLICY_ENGINE_WEAKENED": (
        "Policy guardrail weakened",
        "Relaxes or disables an admission or policy check.",
    ),
    "PDB_DRAIN_DEADLOCK_RISK": (
        "Disruption budget blocks node drains",
        "Configures a PodDisruptionBudget allowing zero evictions, which can "
        "stall routine GKE upgrades.",
    ),
    "WORKLOAD_SCALED_TO_ZERO": (
        "Workload scaled to zero",
        "Sets the replica count to zero, taking the workload offline.",
    ),
    "WORKLOAD_STEEP_SCALE_DOWN": (
        "Steep workload scale-down",
        "Removes a large share of replicas at once, reducing available "
        "capacity.",
    ),
    "DAEMONSET_NODE_FANOUT": (
        "DaemonSet change (every node)",
        "Changes a DaemonSet, which rolls out across every matching node in "
        "the cluster.",
    ),
    "GKE_CLUSTER_NETWORK_CHANGE": (
        "GKE cluster network changed",
        "Modifies cluster networking configuration, which can disrupt "
        "connectivity or recreate resources.",
    ),
    "UNRENDERED_TEMPLATE": (
        "Unrendered template file",
        "Contains template syntax that must be rendered before its final "
        "Kubernetes manifests can be checked.",
    ),
    "UNRENDERED_KUSTOMIZE": (
        "Unrendered Kustomize overlay",
        "Contains Kustomize files that were not rendered into final manifests.",
    ),
    "UNRENDERED_PACKAGE_OR_OVERLAY": (
        "Unrendered package or overlay",
        "Contains a Helm chart or overlay that must be rendered before full "
        "inspection.",
    ),
    "DOCUMENTATION_ONLY": (
        "Documentation only",
        "Touches only documentation files; no cluster or cloud resources "
        "change.",
    ),
    "COMMENT_OR_WHITESPACE_ONLY": (
        "Comments or whitespace only",
        "Makes no functional change to manifests.",
    ),
}

# Friendly labels for all 15 agentic.verify.invariants evaluator names.
INVARIANT_LABELS: dict[str, str] = {
    "command_receipts_present": "Read-only command evidence recorded",
    "diff_max_files": "Changed file count within limit",
    "diff_max_lines": "Changed line count within limit",
    "path_allowlist": "Changes stay within allowed paths",
    "path_denylist": "No restricted paths modified",
    "yaml_field_expr": "Required YAML field values match",
    "all_objects_match": "All touched resources meet policy",
    "no_objects_match": "No disallowed resources matched",
    "system_namespaces_excluded": "Fail-closed webhooks exclude kube-system",
    "no_secret_values": "No hardcoded secrets",
    "no_privileged": "No privileged containers or host namespaces",
    "edit_manifest_match": "Edit matches approved fix recipe",
    "memory_headroom": "Memory request keeps headroom above p95",
    "pdb_allows_disruption": "Disruption budgets allow upgrades",
    "autopilot_ratio": "Autopilot CPU-to-memory ratio",
}

DISRUPTION_LABELS: dict[str, str] = {
    "in-place": "No pod restarts expected (in-place)",
    "drain": "Rolling pod restart / node drain (pods moved to other nodes)",
    "node-recreate": "Node VMs rebuilt (local temporary storage wiped; pods moved)",
    "forces-new": "Resource destroyed and recreated (downtime unless migrated in parallel)",
    "unknown": "Could not be confirmed (unknown; plan or schema needed)",
}

RECIPE_SUMMARIES: dict[str, dict[str, str]] = {
    "blocking-pdb": {
        "why": (
            "Allows at least one pod to be evicted at a time in the "
            "PodDisruptionBudget so Kubernetes can safely drain nodes during "
            "maintenance."
        ),
        "if_ignored": (
            "Routine GKE node upgrades and repairs can stall for up to an hour "
            "per node waiting for pods that cannot be evicted."
        ),
        "rollback": (
            "Revert this PR and let GitOps sync to restore the previous "
            "PodDisruptionBudget values. Recheck allowed disruptions; a "
            "revert cannot undo an eviction."
        ),
    },
    "fsgroup-on-root-mismatch": {
        "why": (
            "Sets fsGroupChangePolicy to OnRootMismatch (or moves a root "
            "fsGroup to a non-root GID) so Kubernetes updates disk ownership "
            "only when the top folder differs."
        ),
        "if_ignored": (
            "Where Kubernetes manages volume permissions, scanning large "
            "directory trees at mount time can delay startup. Check timings "
            "before claiming a slowdown."
        ),
        "rollback": (
            "Revert the pod template and verify the previous settings after "
            "sync. This can restart pods again; a single-replica Recreate "
            "rollout interrupts service. Check nested file ownership separately."
        ),
    },
    "hpa-floors-at-one": {
        "why": (
            "Raises the HorizontalPodAutoscaler minimum replica floor above 1 "
            "so at least one extra copy stays online while another restarts "
            "or moves."
        ),
        "if_ignored": (
            "During quiet periods the app drops to a single copy, so a node "
            "upgrade or crash causes brief downtime or blocks node drains."
        ),
        "rollback": (
            "Revert this PR and let GitOps sync to return minReplicas to its "
            "previous value. Check replica availability after scaling down."
        ),
    },
    "unbound-sa-automount": {
        "why": (
            "Disables automountServiceAccountToken on a ServiceAccount that "
            "has no RBAC bindings, removing an unnecessary Kubernetes API "
            "login token from pods."
        ),
        "if_ignored": (
            "Pods keep receiving a Kubernetes API token they do not need, "
            "widening blast radius if a container is compromised."
        ),
        "rollback": (
            "Revert this PR, let GitOps sync, and restart affected pods so "
            "Kubernetes mounts the token again. Verify workload readiness."
        ),
    },
    "workload-rightsizing": {
        "why": (
            "Adjusts container CPU and memory requests or limits closer to "
            "observed working-set usage while keeping safety headroom."
        ),
        "if_ignored": (
            "Over-requested workloads waste cluster capacity and money; "
            "under-requested workloads risk CPU throttling or OOMKilled "
            "restarts."
        ),
        "rollback": (
            "Revert the sizing change and check rollout readiness after sync. "
            "Restoring the prior values can trigger another restart."
        ),
    },
    "no-pdb": {
        "why": (
            "Adds a PodDisruptionBudget (a rule limiting how many copies of an "
            "app can be stopped at once) for a multi-replica workload while "
            "still allowing voluntary upgrades."
        ),
        "if_ignored": (
            "Routine GKE node upgrades or autoscaler scale-downs can evict all "
            "copies of the workload at the same time and cause downtime."
        ),
        "rollback": (
            "Revert this PR and let GitOps sync to remove the "
            "PodDisruptionBudget if pruning is enabled. Verify removal and "
            "confirm eviction protection is no longer required."
        ),
    },
}

PRICING_SOURCE_LABELS: dict[str, str] = {
    "CLOUD_BILLING_CATALOG_PUBLIC_LIST_PRICE": (
        "public Google Cloud list price (excludes CUDs and discounts)"
    ),
}

REFINEMENT_TRIGGER_LABELS: dict[str, str] = {
    "high_pr_close_rate": "many proposed PRs were closed without merging",
    "high_human_edit_rate": "reviewers frequently edited proposed PRs before merging",
    "high_error_rate": "recent runs failed frequently",
    "repeated_unresolved_findings": (
        "the same findings kept recurring without resolution"
    ),
}

CAPABILITY_TITLES: dict[str, str] = {
    "ad-hoc-advisory-impact": "Advisory and deprecation impact",
    "backup-dr-readiness": "Backup and disaster recovery readiness",
    "blameless-postmortem": "Blameless postmortem",
    "burst-aware-gpu-tpu-efficiency": "GPU and TPU efficiency",
    "cert-and-secret-expiry": "Certificate and secret expiry",
    "connectivity-and-mesh-triage": "Connectivity and service mesh triage",
    "cve-advisory-triage": "CVE and security bulletin impact",
    "extended-channel-and-cuds": "Extended release channel and CUD savings",
    "gitops-policy-health": "GitOps, policy, and quota health",
    "gke-change-impact-preflight": "GKE change impact check",
    "golden-blueprint-drift": "Golden blueprint drift",
    "golden-path-service-onboarding": "Service onboarding check",
    "iac-pr-risk-gate": "Pull request risk check",
    "incident-triage-and-timeline": "Incident triage and timeline",
    "ingress-to-gateway-migration": "Ingress to Gateway API migration",
    "kube-system-addon-guard": "System add-on health",
    "maintenance-policy-precedence": "GKE maintenance policy check",
    "networking-hygiene-audit": "Networking and Gateway API hygiene",
    "node-prerepair-forensics": "Node pre-repair diagnostics",
    "observability-bill-shock": "Observability cost optimization",
    "standard-to-autopilot-migration": "GKE Standard to Autopilot migration",
    "storage-csi-guard": "Storage and volume hygiene",
    "wif-iam-403-tracer": "Workload Identity IAM 403 trace",
    "working-set-rightsizing": "Workload CPU and memory rightsizing",
}

_VALID_SURFACES = frozenset({"pr", "issue", "pr_comment", "chat"})
_FINDING_PREFIX = "<!-- kube-agents-finding:"
_FIRST_ACTION_WORDS = 120
_CHECKBOX = re.compile(r"^[ \t]*[-*+][ \t]+\[ \][ \t]+\S", re.MULTILINE)
_PRE_MERGE = re.compile(r"^##\s+Before (?:you )?merge\b", re.IGNORECASE)
_POST_STEP = re.compile(r"\bafter merg(?:e|ing)\b|\bpost-merge\b", re.IGNORECASE)
# Match copyable instructions, not discussion of changes or audit status codes.
_COMMAND_START = r"(?:^|`|&&|;|\|)[ \t]*(?:\$ )?"
_WRITE_EXAMPLE = re.compile(
    _COMMAND_START + r"(?:kubectl[ \t]+"
    r"(?:(?:--context|--kubeconfig|--namespace|-n)(?:=|[ \t]+)[^\s`]+[ \t]+)*"
    r"(?:delete|apply|patch|annotate|replace|edit|scale|drain)"
    r"(?![ \t]+--dry-run=(?:server|client)\b)"
    r"|gcloud[ \t]+container[ \t]+(?:clusters|node-pools)[ \t]+(?:upgrade|delete|update)"
    r"|argocd[ \t]+app[ \t]+confirm-deletion)[ \t]+[^\s`]",
    re.IGNORECASE | re.MULTILINE,
)
_PLACEHOLDER = re.compile(r"(?<![\w.])\.{3}(?![\w.])|\u2026|<[\w.-]+>")
_KUBECTL = re.compile(_COMMAND_START + r"kubectl[ \t]+([^;|&`\n]+)", re.MULTILINE)
_ISSUE_VERIFY = re.compile(r"^##\s+How to verify after fixing\b", re.IGNORECASE | re.MULTILINE)
_NEXT_SECTION = re.compile(r"^##\s", re.MULTILINE)
_CONTEXT = re.compile(r"(?:^|\s)--(?:context|kubeconfig)(?:=|\s+)[^\s-]")
_FINDING_COPY_RULES = (
    (re.compile(r"automated verification checks", re.I),
     "Label these proposal checks, not verification of a deployed change."),
    (re.compile(r"\bauto-merge:\s*\*{0,2}\s*off\b", re.I),
     "State agent eligibility separately; repository automation can run when marked ready."),
    (re.compile(r"\bfully reversible\b|\bno data loss[.;]", re.I),
     "Describe rollback limits, external steps and any second restart instead of guarantees."),
)
_ACTION_ERROR = f"Put the owner's first visible checklist item within {_FIRST_ACTION_WORDS} words."
_POST_STEP_ERROR = "Move checks run after merge out of the pre-merge checklist."
_WRITE_ERROR = "Give read-only checks. Leave changes and prune approvals to owner review."
_CHECKS = "checks"
_VERIFY = "verify"
_COMMAND = "command"
_EXPECT = "expect"
_PLACEHOLDER_ERROR = "Use complete evidence commands without placeholder arguments."
_CLIPPED_ERROR = "Shorten the command so it is not clipped in the proposal."
_EXPECT_ERROR = "Give an expected result for each after-merge command."
_CONTEXT_ERROR = "Set explicit --context or --kubeconfig on each kubectl verification check."
_REFUSAL = "Finding not published. Correct the draft and retry: "
_SEPARATOR = " "
_VALID_VERDICTS = frozenset({"PASS", "FAIL", "UNKNOWN"})
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{12,64}$")
_CODE_TOKEN_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
_SCREAMING_SNAKE_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
_PR_GATE_MARKER_RE = re.compile(r"^<!-- kube-agents-pr-gate:([0-9a-f]{12}) -->$")
_PR_VERDICT_MARKER_RE = re.compile(
    r"^<!-- kube-agents-pr-verdict:(PASS|FAIL|UNKNOWN) -->$"
)
_PASS_STRAY_FAIL_RE = re.compile(
    r"(?<!no\s)(?<!not\s)(?<!never\s)(?:"
    r"\bBLOCK\s+MERGE\b|\bFAIL\s*\(\s*BLOCK\s*\)|\bStatus\s*:\s*FAIL\b"
    r")",
    re.IGNORECASE,
)
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_DETAILS_TAG_RE = re.compile(r"<details\b[^>]*>|</details\s*>", re.IGNORECASE)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)\s*$")
_TABLE_SEP_RE = re.compile(
    r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$"
)
# Template C only. A failed aggregate gate can coexist with an unknown
# contract and passing assertions. Join a receipt to its own slug, not to a
# guess about which check a friendly label (or the overall verdict) meant.
_CHECK_HEADER = re.compile(r"^\|\s*check\s*\|\s*status\s*\|", re.I)
_CHECK_ROW = re.compile(r"^\|\s*([^|]+)\|\s*(PASS|FAIL|UNKNOWN|N/A)\s*\|", re.I)
_CHECK_SUMMARY = re.compile(r"<summary>\s*All checks and technical details\s*\(([^)]*)\)", re.I)
_CONTRACT_ROW = re.compile(r"contract:\s*([a-z0-9._-]+)", re.I)
_CONTRACT_COMMAND = re.compile(r"\bagentic\.verify\s+check\b", re.I)
_CONTRACT_RECEIPT = re.compile(
    r"--contract(?:=|\s+)[\"']?(?:[^\s\"']*/)?([a-z0-9._-]+)/capability\.yaml\b",
    re.I,
)
_CHECK_EXIT = re.compile(r"\bexit(?:\s+code)?[ :=]+(\d+)\b", re.I)
_CHECK_VERDICT = re.compile(r"\bverdict[ :=]+(pass|fail|unknown)\b", re.I)
_GATE_DECISION = re.compile(r"^[-* ]*merge decision \(verdict\):\s*(pass|fail|unknown)\b", re.I)
_GATE_HEADLINE = re.compile(r"^## PR Check:\s*(passed|blocked|could not verify)\b", re.I)
_GATE_HEADLINE_STATUS = {"passed": "PASS", "blocked": "FAIL", "could not verify": "UNKNOWN"}
_CHECK_EXIT_STATUS = {"0": "PASS", "1": "FAIL", "3": "UNKNOWN"}
_CHECK_COUNTS = "{PASS} passed, {FAIL} failed, {UNKNOWN} unknown, {N/A} N/A"
_CHECK_COUNTS_ERROR = "Recount the check rows separately: {expected}."
_CHECK_ROW_ERROR = "Each check needs one status: PASS, FAIL, UNKNOWN or N/A."
_CHECK_RECEIPT_ERROR = "Match the Contract: {pack} row and receipt to the recorded result ({status})."
_CHECK_RECEIPT_MISSING = "Include one check receipt for Contract: {pack} with its recorded exit code and verdict."
_CHECK_COMMAND_ERROR = "Put each check receipt on its own line with --contract .../<pack-slug>/capability.yaml."
_CHECK_DUPLICATE_ERROR = "Report each executed contract once, using its final result."
_GATE_DECISION_ERROR = "Reconcile the headline, merge decision, verdict marker and failed or unknown checks."
_CHECK_SKIPPED = "N/A"
_CHECK_STATUS_ORDER = {"PASS": 0, _CHECK_SKIPPED: 0, "UNKNOWN": 1, "FAIL": 2}
_TABLE_PIPE = "|"
_INLINE_MARKUP = str.maketrans("", "", "`*")
_SHA256_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")
_ROLLBACK_RE = re.compile(r"\b(?:rollback|roll\s+back|revert|undo)\b", re.IGNORECASE)
_EVIDENCE_H2_RE = re.compile(r"^ {0,3}##\s+evidence\b", re.IGNORECASE)
_METADATA_H_RE = re.compile(r"^ {0,3}#{1,6}\s+metadata\b", re.IGNORECASE)
_TODO_HUMAN_RE = re.compile(r"#\s*TODO\s*\(\s*human\s*\)", re.IGNORECASE)
_INTERNAL_TITLE_SUFFIX_RE = re.compile(
    r"\([a-z0-9-]+\s+(?:pre-pr|advisory|explain|monitor|auto)\)|\bfrom ledger outcomes\b",
    re.IGNORECASE,
)
_HARNESS_BOILERPLATE: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("simulated unattended", re.compile(r"\bsimulated unattended\b", re.IGNORECASE)),
    (
        "generated automatically by the **Platform Agent**",
        re.compile(
            r"generated automatically by the (?:\*\*)?platform agent(?:\*\*)?",
            re.IGNORECASE,
        ),
    ),
    ("kube-agents.verify/v1", re.compile(r"kube-agents\.verify/v1", re.IGNORECASE)),
    ("automerge_eligible", re.compile(r"\bautomerge_eligible\b", re.IGNORECASE)),
    (
        "no files were modified in-pod",
        re.compile(r"no files were modified in-pod", re.IGNORECASE),
    ),
    ("ran capability pack", re.compile(r"\bran capability pack\b", re.IGNORECASE)),
    (
        "normalized external signal",
        re.compile(r"\bnormalized external signal\b", re.IGNORECASE),
    ),
)
_DECORATIVE_EMOJIS: tuple[str, ...] = (
    "\U0001f680",
    "\u2728",
    "\U0001f4cc",
    "\U0001f4a1",
    "\U0001f50d",
    "\u2705",
)
_EM_DASH = "\u2014"
_SPACED_EN_DASH = " \u2013 "


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _scan_fences(text: str) -> tuple[list[str], list[str]]:
    """Split text into lines outside fenced blocks and opening fence languages."""
    lines = _normalize_newlines(text).split("\n")
    outside: list[str] = []
    languages: list[str] = []
    fence_char = ""
    fence_len = 0

    for line in lines:
        if not fence_char:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                marker, info = match.group(1), match.group(2)
                if marker[0] == "`" and "`" in info:
                    outside.append(line)
                    continue
                fence_char = marker[0]
                fence_len = len(marker)
                lang = info.strip().split(None, 1)[0].lower() if info.strip() else ""
                languages.append(lang)
                continue
            outside.append(line)
        else:
            stripped = line.lstrip(" ")
            indent = len(line) - len(stripped)
            if (
                indent <= 3
                and stripped.startswith(fence_char * fence_len)
                and not stripped.lstrip(fence_char).strip()
            ):
                fence_char = ""
                fence_len = 0
    return outside, languages


def strip_code_fences(text: str) -> str:
    """Return ``text`` with fenced code blocks (backtick or tilde) removed."""
    outside, _ = _scan_fences(text)
    return "\n".join(outside)


def strip_details_blocks(text: str) -> str:
    """Return ``text`` with balanced ``<details>...</details>`` blocks removed."""
    parts: list[str] = []
    cursor = 0
    depth = 0
    block_start = -1

    for match in _DETAILS_TAG_RE.finditer(text):
        is_close = match.group(0).startswith("</")
        if not is_close:
            if depth == 0:
                parts.append(text[cursor : match.start()])
                block_start = match.start()
            depth += 1
        elif depth > 0:
            depth -= 1
            if depth == 0:
                cursor = match.end()
                block_start = -1

    if depth > 0 and block_start >= 0:
        parts.append(text[block_start:])
    else:
        parts.append(text[cursor:])
    return "".join(parts)


def strip_html_comments(text: str) -> str:
    """Return ``text`` with ``<!-- ... -->`` HTML comments removed."""
    return _HTML_COMMENT_RE.sub("", text)


def _sanitize_details_body(body: str) -> str:
    """Prevent ``body`` from breaking out of an enclosing ``<details>`` or fence."""
    lines = _normalize_newlines(body).strip().split("\n")
    if lines == [""]:
        return ""
    fence_char = ""
    fence_len = 0
    depth = 0
    out: list[str] = []

    def _replace_tag(match: re.Match[str]) -> str:
        nonlocal depth
        token = match.group(0)
        if token.startswith("</"):
            if depth > 0:
                depth -= 1
                return token
            return "&lt;" + token[1:]
        depth += 1
        return token

    for line in lines:
        if not fence_char:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                marker, info = match.group(1), match.group(2)
                if not (marker[0] == "`" and "`" in info):
                    fence_char = marker[0]
                    fence_len = len(marker)
                    out.append(line)
                    continue
            out.append(_DETAILS_TAG_RE.sub(_replace_tag, line))
        else:
            out.append(line)
            stripped = line.lstrip(" ")
            indent = len(line) - len(stripped)
            if (
                indent <= 3
                and stripped.startswith(fence_char * fence_len)
                and not stripped.lstrip(fence_char).strip()
            ):
                fence_char = ""
                fence_len = 0

    if fence_char:
        out.append(fence_char * fence_len)
    if depth > 0:
        out.extend("</details>" for _ in range(depth))
    return "\n".join(out)


def render_details(summary: str, body: str) -> str:
    """Render a GFM ``<details>`` block with blank lines around inner Markdown."""
    safe_summary = (
        " ".join(str(summary).split()).replace("<", "&lt;").replace(">", "&gt;")
    )
    cleaned_body = _sanitize_details_body(str(body))
    if not cleaned_body:
        return f"<details>\n<summary>{safe_summary}</summary>\n\n</details>"
    return (
        f"<details>\n<summary>{safe_summary}</summary>\n\n"
        f"{cleaned_body}\n\n</details>"
    )


def format_pr_gate_markers(head_sha: str, verdict: str) -> str:
    """Return the exact two-line PR gate dedupe and verdict HTML comment markers."""
    cleaned_sha = str(head_sha).strip().lower()
    if not _HEX_SHA_RE.fullmatch(cleaned_sha):
        raise ValueError(
            f"head_sha must be at least 12 hex characters, got {head_sha!r}"
        )
    cleaned_verdict = str(verdict).strip().upper()
    if cleaned_verdict not in _VALID_VERDICTS:
        raise ValueError(
            f"verdict must be one of {sorted(_VALID_VERDICTS)}, got {verdict!r}"
        )
    return (
        f"<!-- kube-agents-pr-gate:{cleaned_sha[:12]} -->\n"
        f"<!-- kube-agents-pr-verdict:{cleaned_verdict} -->"
    )


_FINDING_MARKER_PACK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_FINDING_MARKER_FP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,255}\Z")


def format_finding_marker(pack: str, fingerprint: str) -> str:
    """Return the exact ``<!-- kube-agents-finding:<pack>:<fingerprint> -->`` marker."""
    cleaned_pack = str(pack).strip()
    cleaned_fp = str(fingerprint).strip()
    if not cleaned_pack or not cleaned_fp:
        raise ValueError("pack and fingerprint must both be non-empty")
    for label, value, pattern in (
        ("pack", cleaned_pack, _FINDING_MARKER_PACK_RE),
        ("fingerprint", cleaned_fp, _FINDING_MARKER_FP_RE),
    ):
        if (
            ":" in value
            or "--" in value
            or "<!--" in value
            or "-->" in value
            or "--!>" in value
            or any(ch.isspace() for ch in value)
            or not pattern.fullmatch(value)
        ):
            raise ValueError(
                f"{label} must match {pattern.pattern} without ':', '--', or whitespace: {value!r}"
            )
    return f"<!-- kube-agents-finding:{cleaned_pack}:{cleaned_fp} -->"


def format_risk_reason(reason: str) -> str:
    """Translate ``CODE: detail`` or ``CODE`` into plain English."""
    text = str(reason).strip()
    if not text:
        return ""
    if ":" in text:
        raw_code, raw_detail = text.split(":", 1)
        code = raw_code.strip()
        detail = raw_detail.strip()
        if code in RISK_CODE_LABELS:
            label, why = RISK_CODE_LABELS[code]
            return f"{label}: {detail}" if detail else f"{label}: {why}"
        if _CODE_TOKEN_RE.fullmatch(code):
            human = code.lower().replace("_", " ")
            return f"{human}: {detail}" if detail else human
        return text
    if text in RISK_CODE_LABELS:
        label, why = RISK_CODE_LABELS[text]
        return f"{label}: {why}"
    if _CODE_TOKEN_RE.fullmatch(text):
        return text.lower().replace("_", " ")
    return text


def format_invariant_label(name: str) -> str:
    """Translate an ``agentic.verify.invariants`` evaluator name into plain English."""
    key = str(name).strip()
    if key in INVARIANT_LABELS:
        return INVARIANT_LABELS[key]
    if not key:
        return ""
    return key.replace("_", " ").capitalize()


def format_disruption(disruption: str) -> str:
    """Translate a runtime disruption token into plain English."""
    key = str(disruption).strip().lower()
    if key in DISRUPTION_LABELS:
        return DISRUPTION_LABELS[key]
    if not key:
        return DISRUPTION_LABELS["unknown"]
    return f"{key.replace('-', ' ').capitalize()} ({key})"


def format_refinement_trigger(code: str) -> str:
    """Translate a ledger refinement trigger code into plain English."""
    key = str(code).strip().lower()
    if key in REFINEMENT_TRIGGER_LABELS:
        return REFINEMENT_TRIGGER_LABELS[key]
    return key.replace("_", " ")


def friendly_capability_name(slug: str) -> str:
    """Return a plain-English title for a capability pack slug."""
    key = str(slug).strip().lower()
    if key in CAPABILITY_TITLES:
        return CAPABILITY_TITLES[key]
    return " ".join(part.capitalize() for part in key.replace("_", "-").split("-") if part)


def _table_column_count(separator_line: str) -> int:
    stripped = separator_line.strip().strip("|")
    return len([cell for cell in stripped.split("|") if cell.strip()])


def _find_screaming_snake(lines: list[str]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for line in lines:
        for match in _SCREAMING_SNAKE_RE.finditer(line):
            token = match.group(0)
            if token not in seen:
                seen.add(token)
                found.append(token)
    return found


def _verification_errors(text: str) -> list[str]:
    errors = []
    for match in _KUBECTL.finditer(text):
        arguments = match.group(1)
        if not _CONTEXT.search(arguments):
            errors.append(_CONTEXT_ERROR)
        if _PLACEHOLDER.search(arguments):
            errors.append(_PLACEHOLDER_ERROR)
    return errors


def _finding_errors(text: str, prose: str, visible: str) -> list[str]:
    """Reject stale template advice, including claims hidden inside details."""
    errors = [hint for rule, hint in _FINDING_COPY_RULES if rule.search(prose)]
    action = _CHECKBOX.search(visible)
    if not action or len(visible[:action.start()].split()) > _FIRST_ACTION_WORDS:
        errors.append(_ACTION_ERROR)
    before = False
    for line in visible.splitlines():
        if _HEADING_RE.match(line):
            before = bool(_PRE_MERGE.match(line))
        elif before and _CHECKBOX.match(line) and _POST_STEP.search(line):
            errors.append(_POST_STEP_ERROR)
            break
    if _WRITE_EXAMPLE.search(text):
        errors.append(_WRITE_ERROR)
    # In issue reports inspect the verification section, not historical receipts.
    checks = _ISSUE_VERIFY.search(text)
    if checks:
        section = _NEXT_SECTION.split(text[checks.end():], maxsplit=1)[0]
        errors.extend(_verification_errors(strip_details_blocks(section)))
    return list(dict.fromkeys(errors))


def require_reviewable_finding(
    body: str, *, surface: str, evidence: dict | None = None, command_limit: int | None = None,
) -> None:
    """Check marked findings before publication. Ordinary descriptions remain advisory."""
    if not body.lstrip().startswith(_FINDING_PREFIX):
        return
    errors = lint_markdown(body, surface=surface)["errors"]
    if evidence is not None:
        # The submitter already validated the shape. Check the raw commands before
        # rendering clips them, and don't echo their contents into an error.
        for group in (_CHECKS, _VERIFY):
            for item in evidence[group]:
                command = item[_COMMAND]
                if command_limit is not None and len(command) > command_limit:
                    errors.append(_CLIPPED_ERROR)
                if _PLACEHOLDER.search(command):
                    errors.append(_PLACEHOLDER_ERROR)
                if _WRITE_EXAMPLE.search(command):
                    errors.append(_WRITE_ERROR)
                if group == _VERIFY:
                    if not item.get(_EXPECT):
                        errors.append(_EXPECT_ERROR)
                    errors.extend(_verification_errors(command))
    if errors:
        raise ValueError(_REFUSAL + _SEPARATOR.join(dict.fromkeys(errors)))


def _pr_check_errors(prose: str, verdict: str) -> list[str]:
    """Check the draft's internal evidence, not the truth of external receipts."""
    errors = []
    counts = dict.fromkeys(_CHECK_STATUS_ORDER, 0)
    contracts = {}
    receipts = {}
    summary = None
    in_table = False
    for raw in prose.splitlines():
        line = raw.strip().translate(_INLINE_MARKUP)
        if _CHECK_HEADER.match(line):
            in_table = True
            continue
        if in_table and line.startswith(_TABLE_PIPE):
            if _TABLE_SEP_RE.fullmatch(line):
                continue
            row = _CHECK_ROW.match(line)
            if not row:
                errors.append(_CHECK_ROW_ERROR)
                continue
            label, status = row[1].strip(), row[2].upper()
            counts[status] += 1
            contract = _CONTRACT_ROW.fullmatch(label)
            if contract:
                pack = contract[1].lower()
                if pack in contracts:
                    errors.append(_CHECK_DUPLICATE_ERROR)
                contracts[pack] = status
            continue
        in_table = False
        if match := _CHECK_SUMMARY.search(line):
            summary = match[1].strip()
        headline = _GATE_HEADLINE.match(line)
        decision = _GATE_DECISION.match(line)
        if (headline and _GATE_HEADLINE_STATUS[headline[1].lower()] != verdict) or (
            decision and decision[1].upper() != verdict
        ):
            errors.append(_GATE_DECISION_ERROR)
        command = _CONTRACT_COMMAND.search(line)
        if not command:
            continue
        receipt = _CONTRACT_RECEIPT.search(line, command.end())
        if _CONTRACT_COMMAND.search(line, command.end()) or (not receipt and _CHECK_EXIT.search(line)):
            errors.append(_CHECK_COMMAND_ERROR)
        elif receipt:
            pack = receipt[1].lower()
            code = _CHECK_EXIT.search(line, receipt.end())
            reported = _CHECK_VERDICT.search(line, receipt.end())
            status = _CHECK_EXIT_STATUS.get(code[1] if code else "", "UNKNOWN")
            if not code or not reported:
                errors.append(_CHECK_RECEIPT_MISSING.format(pack=pack))
            elif reported[1].upper() != status:
                errors.append(_CHECK_RECEIPT_ERROR.format(pack=pack, status=status))
            if pack in receipts:
                errors.append(_CHECK_DUPLICATE_ERROR)
            receipts[pack] = status
    expected = _CHECK_COUNTS.format_map(counts)
    if (summary is not None or any(counts.values())) and (summary or "").lower() != expected.lower():
        errors.append(_CHECK_COUNTS_ERROR.format(expected=expected))
    if any(count and _CHECK_STATUS_ORDER[s] > _CHECK_STATUS_ORDER.get(verdict, 0) for s, count in counts.items()):
        errors.append(_GATE_DECISION_ERROR)
    for pack, status in contracts.items():
        if status != _CHECK_SKIPPED and pack not in receipts:
            errors.append(_CHECK_RECEIPT_MISSING.format(pack=pack))
    for pack, status in receipts.items():
        if contracts.get(pack) != status:
            errors.append(_CHECK_RECEIPT_ERROR.format(pack=pack, status=status))
    return errors


def lint_markdown(
    text: str,
    *,
    surface: str,
    title: str = "",
    head_sha: str = "",
) -> dict[str, Any]:
    """Check Markdown output against the reader-first contract for ``surface``.

    Returns ``{"ok": bool, "errors": list[str], "warnings": list[str]}``.
    """
    if surface not in _VALID_SURFACES:
        raise ValueError(
            f"surface must be one of {sorted(_VALID_SURFACES)}, got {surface!r}"
        )

    errors: list[str] = []
    warnings: list[str] = []

    normalized = _normalize_newlines(text)
    raw_lines = normalized.split("\n")
    outside_lines, fence_langs = _scan_fences(normalized)
    no_fences = "\n".join(outside_lines)
    no_fences_no_comments = strip_html_comments(no_fences)
    # Strip HTML comments before <details> blocks so commented tags cannot hide prose.
    visible = strip_details_blocks(no_fences_no_comments)
    visible_lines = visible.split("\n")
    nonempty_visible = [line for line in visible_lines if line.strip()]

    if surface == "pr_comment":
        line1 = raw_lines[0] if raw_lines else ""
        line2 = raw_lines[1] if len(raw_lines) > 1 else ""
        gate_match = _PR_GATE_MARKER_RE.fullmatch(line1)
        if not gate_match:
            errors.append(
                "Line 1 must be '<!-- kube-agents-pr-gate:<12hex> -->'."
            )
        elif head_sha:
            expected_sha = head_sha.strip().lower()[:12]
            if gate_match.group(1) != expected_sha:
                errors.append(
                    f"Line 1 gate marker SHA {gate_match.group(1)!r} does not "
                    f"match head_sha prefix {expected_sha!r}."
                )
        verdict_match = _PR_VERDICT_MARKER_RE.fullmatch(line2)
        verdict = ""
        if not verdict_match:
            errors.append(
                "Line 2 must be '<!-- kube-agents-pr-verdict:<PASS|FAIL|UNKNOWN> -->'."
            )
        else:
            verdict = verdict_match.group(1)
            errors.extend(_pr_check_errors(no_fences_no_comments, verdict))
        if verdict == "PASS":
            stray = _PASS_STRAY_FAIL_RE.search(no_fences_no_comments)
            if stray:
                errors.append(
                    f"PASS comment contains stray failure token {stray.group(0)!r} "
                    "outside code fences."
                )
        if any(lang == "suggestion" for lang in fence_langs):
            warnings.append(
                "Avoid fenced 'suggestion' blocks in PR conversation comments "
                "(GitHub ignores them outside inline review threads); use 'diff'."
            )
        if not re.search(r"\bverdict\b", no_fences_no_comments, re.IGNORECASE):
            warnings.append("PR review comment should include 'Verdict' outside code fences.")
        if not re.search(r"\bblast\s+radius\b", no_fences_no_comments, re.IGNORECASE):
            warnings.append(
                "PR review comment should include 'Blast Radius' outside code fences."
            )

    elif surface == "chat":
        if _DETAILS_TAG_RE.search(no_fences):
            errors.append(
                "Chat messages must not contain <details> tags (Web Console, "
                "Slack, and Google Chat render them literally)."
            )
        if "<!-- kube-agents-" in no_fences:
            errors.append(
                "Chat messages must not contain '<!-- kube-agents-' HTML comments "
                "(Web Console renders them literally)."
            )
        if len(normalized) > 4000:
            errors.append(
                f"Chat message is {len(normalized)} characters, exceeding the "
                "4000-character Google Chat truncation limit."
            )
        elif len(normalized) > 2000:
            warnings.append(
                f"Chat message is {len(normalized)} characters, above the "
                "2000-character target."
            )
        if any(
            _TABLE_SEP_RE.match(line) and _table_column_count(line) > 3
            for line in outside_lines
        ):
            warnings.append(
                "Chat message contains a Markdown table with more than 3 columns."
            )
        if _SHA256_RE.search(visible):
            warnings.append(
                "Chat message contains a full 64-character SHA-256 digest; "
                "use a 12-character prefix or link to the PR/issue."
            )

    elif surface in ("pr", "issue"):
        if normalized.lstrip().startswith(_FINDING_PREFIX):
            errors.extend(_finding_errors(normalized, no_fences_no_comments, visible))
        nf_lines = no_fences_no_comments.split("\n")
        if any(
            (m := _HEADING_RE.match(line)) is not None and len(m.group(1)) == 1
            for line in nf_lines
        ):
            errors.append(
                f"{surface.upper()} body must not contain a raw H1 ('# ') heading; "
                "the forge already renders the title as H1."
            )
        seen_h2 = False
        for line in visible_lines:
            match = _HEADING_RE.match(line)
            if not match:
                continue
            level = len(match.group(1))
            if level == 2:
                seen_h2 = True
            elif level >= 3 and not seen_h2:
                warnings.append(
                    f"Heading level H{level} appears before any H2 ('##') heading."
                )
                break
        if nonempty_visible:
            first = nonempty_visible[0]
            second = nonempty_visible[1] if len(nonempty_visible) > 1 else ""
            is_table = first.lstrip().startswith("|") or (
                "|" in first and bool(_TABLE_SEP_RE.match(second))
            )
            if is_table or _METADATA_H_RE.match(first):
                warnings.append(
                    "First visible block is a table or Metadata heading; lead "
                    "with a 1-2 sentence plain-English takeaway instead."
                )
        if _SHA256_RE.search(visible):
            warnings.append(
                "Full 64-character SHA-256 digest appears outside <details> "
                "and code fences; tuck digests inside <details>."
            )
        if surface == "pr":
            if not _ROLLBACK_RE.search(no_fences_no_comments):
                warnings.append(
                    "PR body does not explain how to rollback, revert, or undo "
                    "the change."
                )
            evidence_count = sum(1 for line in nf_lines if _EVIDENCE_H2_RE.match(line))
            if evidence_count > 1:
                warnings.append("PR body contains duplicate '## Evidence' headings.")
            elif evidence_count == 1:
                warnings.append(
                    "PR body already contains '## Evidence' (submit_suggestion.py "
                    "appends it automatically, which would duplicate the heading)."
                )

    # Shared visible-text checks (outside <details>, code fences, HTML comments).
    for label, pattern in _HARNESS_BOILERPLATE:
        if pattern.search(visible):
            warnings.append(
                f"Visible text contains internal harness boilerplate ({label!r})."
            )

    heading_lines = [line for line in visible_lines if _HEADING_RE.match(line)]
    checked_top = list(dict.fromkeys(heading_lines + nonempty_visible[:3]))
    screaming = _find_screaming_snake(checked_top)
    if screaming:
        warnings.append(
            "Visible heading or opening lines contain raw SCREAMING_SNAKE_CASE "
            f"token(s): {', '.join(screaming)}. Translate to plain English or "
            "move inside <details>."
        )

    if _EM_DASH in visible or _SPACED_EN_DASH in visible:
        warnings.append(
            "Visible text contains an em dash or spaced en dash; use periods, "
            "commas, parentheses, colons, ASCII hyphens, or '->'."
        )

    found_emojis = [emoji for emoji in _DECORATIVE_EMOJIS if emoji in visible]
    if found_emojis:
        warnings.append(
            "Visible text contains decorative emoji(s); use plain-text labels "
            "instead."
        )

    for idx, line in enumerate(visible_lines):
        if _HEADING_RE.match(line) and _TODO_HUMAN_RE.search(line):
            warnings.append(
                "Avoid '# TODO(human)' inside a heading; use 'Decisions needed'."
            )
            break
        if (
            "|" in line
            and idx + 1 < len(visible_lines)
            and _TABLE_SEP_RE.match(visible_lines[idx + 1])
            and _TODO_HUMAN_RE.search(line)
        ):
            warnings.append(
                "Avoid '# TODO(human)' inside a table header; use 'Decisions needed'."
            )
            break

    if title:
        stripped_title = title.strip()
        if len(stripped_title) > 100:
            warnings.append(
                f"Title is {len(stripped_title)} characters (keep at or under 100)."
            )
        if _INTERNAL_TITLE_SUFFIX_RE.search(stripped_title):
            warnings.append(
                "Title contains an internal pack/mode or ledger suffix."
            )
        if _EM_DASH in stripped_title or _SPACED_EN_DASH in stripped_title:
            warnings.append("Title contains an em dash or spaced en dash.")
        if any(emoji in stripped_title for emoji in _DECORATIVE_EMOJIS):
            warnings.append("Title contains a decorative emoji.")
        title_screaming = _find_screaming_snake([stripped_title])
        if title_screaming:
            warnings.append(
                "Title contains raw SCREAMING_SNAKE_CASE token(s): "
                f"{', '.join(title_screaming)}."
            )

    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m agentic.formatting",
        description="Format and lint kube-agents Markdown outputs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    lint_cmd = sub.add_parser("lint", help="Lint a Markdown file for UX issues.")
    lint_cmd.add_argument(
        "--surface",
        required=True,
        choices=sorted(_VALID_SURFACES),
        help="Target output surface.",
    )
    lint_cmd.add_argument("--title", default="", help="Optional PR or issue title.")
    lint_cmd.add_argument(
        "--head-sha",
        default="",
        help="Optional PR head SHA (for pr_comment line-1 marker verification).",
    )
    lint_cmd.add_argument(
        "file",
        help="Path to the Markdown file to lint (or '-' to read stdin).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "lint":
        if args.file == "-":
            content = sys.stdin.read()
        else:
            content = Path(args.file).read_text(encoding="utf-8")
        result = lint_markdown(
            content,
            surface=args.surface,
            title=args.title,
            head_sha=args.head_sha,
        )
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
