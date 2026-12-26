# Golden Blueprint Drift Reference

Use this reference with `conformance-auditor` and `agentic.capabilities blueprint-diff` to evaluate GKE clusters against `.kube-agents/blueprint.yaml` and `.kube-agents/intent.yaml`.

## 1. Contract Schemas

### `blueprint.yaml` (`kube-agents.blueprint/v1`)

- `defaults`: map of dot-path field names (for example `releaseChannel.channel`, `shieldedNodes.enabled`, `addonsConfig.dnsCacheConfig.enabled`, `networkConfig.datapathProvider`) to expected values.
- `cohorts`: ordered list of `{name, match, set}` overrides. Later matching cohorts overwrite earlier cohort values for the same field. Supported `match` keys: `env`, `autopilot` (bool), `region` (matches both regional locations and zones in that region), `labels` (checks `resourceLabels` and `labels`), and `name_glob` (fnmatch string or list).
- `required_fields`: list of dot-paths that must be present (non-null) on every cluster. Missing required fields appear in `unevaluated` (never silently treated as compliant).

### `intent.yaml` (`kube-agents.intent/v1` or `paths:`-compatible)

- `paths`: optional list of relative path prefixes (preserved for repo compatibility).
- `exceptions`: list of `{id, clusters, field, reason, value?, owner?, expires_at?}`.
  - `clusters`: exact name or fnmatch glob (string or list).
  - `value`: optional; when set, the exception applies only if the cluster's actual value matches `value`.
  - `expires_at`: ISO-8601 date (`YYYY-MM-DD`, treated as `23:59:59Z`) or UTC timestamp (`...Z`).

## 2. Collecting Fleet Facts

`agentic.fleet_query gcp` projects `container.googleapis.com` cluster list and get responses to `{name, location, status, id}` only (per `api_policy`). For full cluster blueprint attributes across a GCP project, run a single projected `gcloud container clusters list` command requesting every field referenced in `blueprint.yaml` plus `name`, `location`, `status`, `autopilot.enabled`, and `resourceLabels`:

```bash
gcloud container clusters list \
  --project=<project> \
  --format="json(name,location,status,currentMasterVersion,autopilot.enabled,releaseChannel.channel,networkConfig.datapathProvider,shieldedNodes.enabled,workloadIdentityConfig.workloadPool,addonsConfig.dnsCacheConfig.enabled,addonsConfig.gkeBackupAgentConfig.enabled,addonsConfig.gcsFuseCsiDriverConfig.enabled,resourceLabels)"
```

Expand the projection list if `blueprint.yaml` checks additional fields (such as `loggingConfig`, `monitoringConfig`, `binaryAuthorization`, `privateClusterConfig`, or `masterAuthorizedNetworksConfig`). Keep the projection tight so large fleets stay below output caps.

Notes on GKE cluster JSON:

- Standard clusters often omit `autopilot.enabled` (handled as `false` when matching `autopilot: false` in `blueprint-diff`).
- Do not generalize that matching convention. A projected `notificationConfig.pubsub: {}` does not report `enabled`. Against expected `true`, a missing non-required flag can produce `drifted` with `actual: null`. Report that comparison and any expired exception without asserting that notifications are disabled. Check the effective setting or documented default separately.
- Missing `networkConfig.datapathProvider` is not proof of a legacy dataplane. Keep global `required_fields` results even for clusters that match no cohort. Check the projection and intended scope; do not drop a requirement just to clear `unevaluated` rows.
- A matching maintenance recurrence establishes only that field. Verify start, end and recurrence over the relevant window before claiming specific hours or minimum-duration compliance.

For a claimed cleanup, compare the stated goal, the fields actually declared at the inspected Git revision and the effective live settings. For logging, check `loggingService` and `loggingConfig.componentConfig.enableComponents`; report monitoring separately. If Git omits the fields but logging is still off, the intended result is not visible. Omission, comments and `Synced` or `Ready` do not explain why. Check the applied diff, field ownership and reconciliation history before assigning cause. Without a binding rule, report the discrepancy, not a policy violation.

## 3. Running `blueprint-diff`

Write or confirm the JSON facts file (accepts a JSON list of cluster objects, a `{"clusters": [...]}` object, or a `{name: facts}` mapping), then run:

```bash
python3 -m agentic.capabilities blueprint-diff \
  --blueprint .kube-agents/blueprint.yaml \
  --facts <facts.json> \
  --intent .kube-agents/intent.yaml
```

Omit `--intent` only when no `intent.yaml` file exists. Never pass a fake future `--now` to hide expired exceptions.

Also validate the repository's `.kube-agents/` directory when helpful:

```bash
python3 -m agentic.capabilities validate --repo-dir <repo-dir>
```

## 4. Interpreting Output

In PR reviews, report what the **draft** policy and exceptions show against the captured facts at review time. Merging updates the policy files. A later audit depends on the revision, facts and exception expiry at that time. Only predict automation when a verified trigger covers that event, branch and path. A PR check does not establish a post-merge audit; cite a completed run and its output before claiming drift was recorded.

Read `summary` and every bucket from `kube-agents.blueprint-diff/v1`:

- **`drifted`**: Actionable non-compliance against the effective `cohort` (or `defaults`). Note whether a drift entry carries `expired_exception_id`.
- **`excepted`**: Clusters with an active matching `intent.yaml` exception. Do NOT classify these as actionable drift. List them separately with `exception_id`, `owner`, `reason`, and `expires_at`.
- **`expired_exceptions`**: Every expired exception that matched a cluster/field:
  - If also in `drifted`: flag as `warning` (or `critical` for security/prod fields) requiring either drift remediation or a reviewed PR extending `expires_at` with an owner and reason.
  - If in `compliant`: flag as `info`/`warning` cleanup so stale exceptions are pruned from `intent.yaml`.
- **`unevaluated`**: Clusters missing a `required_fields` entry. Never report as compliant; check whether the field was omitted from the JSON projection or unset on the cluster.
- **`compliant`**: Include counts in the summary line (and individual rows only if `include_compliant: true` or the user asks).

## 5. Remediation

- Distinguish edits to the audit contract from edits to the cluster. For confirmed drift, propose an authorized repo-native fix in the owning Terraform or Config Connector configuration. Review the actual plan or manifest diff for replacement, rollout and rollback risks before classifying a future repair. A policy-only `in-place` verdict does not extend to that repair.
- For intentional temporary variance or expired exceptions: draft a PR updating `.kube-agents/intent.yaml` (adding/renewing with `owner`, `reason`, and a bounded `expires_at`, or removing an obsolete expired exception).
- Never mutate clusters directly or treat the fleet majority as the blueprint when `blueprint.yaml` is absent.
