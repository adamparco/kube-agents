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
- Unset optional boolean fields (such as `addonsConfig.gkeBackupAgentConfig.enabled` when disabled, or `networkConfig.datapathProvider` on legacy dataplane clusters) resolve to `null` in `blueprint-diff`. Explain this clearly when reporting drift rather than implying a missing API read.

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

Read `summary` and every bucket from `kube-agents.blueprint-diff/v1`:

- **`drifted`**: Actionable non-compliance against the effective `cohort` (or `defaults`). Note whether a drift entry carries `expired_exception_id`.
- **`excepted`**: Clusters with an active matching `intent.yaml` exception. Do NOT classify these as actionable drift. List them separately with `exception_id`, `owner`, `reason`, and `expires_at`.
- **`expired_exceptions`**: Every expired exception that matched a cluster/field:
  - If also in `drifted`: flag as `warning` (or `critical` for security/prod fields) requiring either drift remediation or a reviewed PR extending `expires_at` with an owner and reason.
  - If in `compliant`: flag as `info`/`warning` cleanup so stale exceptions are pruned from `intent.yaml`.
- **`unevaluated`**: Clusters missing a `required_fields` entry. Never report as compliant; check whether the field was omitted from the JSON projection or unset on the cluster.
- **`compliant`**: Include counts in the summary line (and individual rows only if `include_compliant: true` or the user asks).

## 5. Remediation

- For real drift: draft a repo-native Terraform (`google_container_cluster`) or Config Connector (`ContainerCluster`) PR updating the drifted attribute. Note disruptive attributes (such as changing `networkConfig.datapathProvider` to `ADVANCED_DATAPATH`, which forces cluster recreation) before proposing a change.
- For intentional temporary variance or expired exceptions: draft a PR updating `.kube-agents/intent.yaml` (adding/renewing with `owner`, `reason`, and a bounded `expires_at`, or removing an obsolete expired exception).
- Never mutate clusters directly or treat the fleet majority as the blueprint when `blueprint.yaml` is absent.
