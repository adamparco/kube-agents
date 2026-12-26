# Backup and DR Readiness Reference

Use this reference with `conformance-auditor` to audit stateful workload backup coverage and draft isolated ephemeral restore-drill plans. Always refer to **Backup for GKE** by its full name to distinguish it from Google Cloud Backup and DR Service.

## 1. Collecting Coverage Evidence

1. **Stateful namespace inventory**:
   - Query `statefulsets` and `persistentvolumeclaims` via `agentic.fleet_query k8s` (excluding `exclude_namespaces`). Also inspect `persistentvolumes` and `storageclasses` to verify CSI provisioners.
   - Any non-excluded namespace containing a `StatefulSet` or a bound `PVC` is a stateful namespace requiring coverage (unless exempted in `.kube-agents/intent.yaml`). For a named workload, trace its actual mounts to each claim, including metadata or journal volumes. Templates alone can miss existing claims.
2. **Backup for GKE**:
   - For live agent status, use one authorized projected `gcloud` read: `list` for a project or `describe` for a specific cluster. Keep the full `addonsConfig` parent. Fleet Query's cluster list/get returns discovery fields only (`name`, `location`, `status`, `id`), not add-on settings.
     ```bash
     # Fleet
     gcloud container clusters list --project=PROJECT --format='json(name,location,addonsConfig)'
     # Single cluster instead
     gcloud container clusters describe CLUSTER --project=PROJECT --location=LOCATION --format='json(name,location,addonsConfig)'
     ```
   - Inspect `addonsConfig.gkeBackupAgentConfig.enabled` in the returned rows or supplied fixtures. Count explicit `true` and `false` separately. If the parent was requested but the config or flag is missing, report which was omitted. A blank leaf projection does not establish that its parent is absent. If the projection never requested the field or its parent, the setting was not checked. Do not infer `false` in either case. For agent status alone, stop here and note that coverage was not assessed.
   - Keep Git and live state separate. A directory listing establishes paths; cite the revision and manifest settings only when inspected. A documented owner outside the repo can explain a missing manifest without saying anything about the live agent.
   - Discovery of `gkebackup.gke.io` shows which Backup for GKE APIs are served, not agent health, a schedule, successful backups or a working restore. Count current instances only from an object list and retain its scope. Zero current jobs does not rule out retained cloud backups.
   - For application consistency, list both `ProtectedApplication` and `ProtectedApplicationGroup` when served and in scope. Report each count and namespace separately. Empty lists show no coordination declared through those resources there, not the absence of external protection. Verify workload selection, quiescing or consistent checkpoints across all required volumes and evidence that hooks succeeded for the chosen backup. An enabled agent or a crash-consistent snapshot alone cannot establish this.
   - For coverage, use `agentic.fleet_query gcp` for Backup for GKE plans and recent backups:
     ```bash
     python3 -m agentic.fleet_query gcp \
       --path gkebackup.googleapis.com/v1/projects/<project>/locations/-/backupPlans \
       --project <project> \
       --auth-mode auto
     ```
     ```bash
     python3 -m agentic.fleet_query gcp \
       --path gkebackup.googleapis.com/v1/projects/<project>/locations/<location>/backupPlans/<plan>/backups \
       --project <project> \
       --auth-mode auto
     ```
   - Pass `--auth-mode adc` only when configured outside a credential broker. If the Backup for GKE API is disabled or unreachable, mark it `unevaluated` rather than `clean`.
3. **Velero** (`velero.io/v1`):
   - Report what API discovery returned and which workloads, namespaces and exclusions the search covered. An empty group and no matching workload names mean no local Velero restore path was established by those checks. Do not turn a discovery or name search into a definitive installation verdict, absence of all backup data or impossibility of recovery. Skip unsupported object reads if the API is absent.
   - When served, query `schedules`, `backups`, `backupstoragelocations`, and `volumesnapshotlocations` via `agentic.fleet_query k8s`.
4. **Recovery decision**: For RPO sign-off, cite the latest retained successful backup, UTC recovery point, age against the requested objective, namespace selection and included volume data. State what would change a negative decision. Report each log search's actual region and time window separately. Empty job, snapshot or log results do not prove a breach or success. Apply missing-coverage and zero-success findings below only after checking the relevant inventory; an incomplete or denied read leaves coverage unverified. Verify a usable target and restore validation separately. Never run a restore to answer a discovery question.

## 2. Conformance Checks

| Check                          | What to Inspect                                                                                                                                                                                                                                                                                                                                                                                          | Severity / Condition                                                                                                 |
| ------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| **Missing coverage**           | Stateful namespace not matched by any active (non-paused, non-deactivated) Backup for GKE `BackupPlan` (`allNamespaces`, `selectedNamespaces`, `selectedApplications`) or Velero `Schedule` (`includedNamespaces`, not in `excludedNamespaces`, not `paused: true`).                                                                                                                                     | `critical`                                                                                                           |
| **Volume / Secret inclusion**  | Backup for GKE `backupConfig.includeVolumeData` and `backupConfig.includeSecrets` (Velero `includeClusterResources` / `snapshotVolumes` / `defaultVolumesToFsBackup`). **Both Backup for GKE flags default to `false`**; omitting them silently yields config-only backups!                                                                                                                              | `critical` if `includeVolumeData` is false on a stateful plan; `warning` if `includeSecrets` is false when required. |
| **CSI compatibility**          | PV/StorageClass `provisioner`. Expect CSI drivers (`pd.csi.storage.gke.io`, `filestore.csi.storage.gke.io`) and a matching `VolumeSnapshotClass` where snapshots are used. Flag legacy in-tree `kubernetes.io/gce-pd`, `kubernetes.io/no-provisioner`, `hostPath`, or `emptyDir` backing stateful data. Note: Hyperdisk ML and Hyperdisk Balanced HA require GKE 1.33.1-gke.1959000+ for Backup for GKE. | `critical` for legacy in-tree / non-CSI PV with no CSI migration or filesystem backup.                               |
| **RPO drift**                  | Time since latest `SUCCEEDED` (Backup for GKE) or `Completed` (Velero) backup `completeTime` / `completionTimestamp` vs plan's `targetRpoMinutes` or `default_rpo_hours` (default `24h`). Compute exact hours in one `agentic.fleet_query analyze` call using `datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))` (no `import`).                                                                | `critical` if `> 2x` RPO or zero successful backups; `warning` if `> 1x` RPO.                                        |
| **Failed / stuck backups**     | Backup state `FAILED`, `PartiallyFailed`, `DELETING`, or `CREATING` / `IN_PROGRESS` older than `backup_stuck_hours` (default `4h`). Check Velero `BackupStorageLocation.status.phase != Available`.                                                                                                                                                                                                      | `critical`                                                                                                           |
| **Cross-region replication**   | Compare Backup for GKE `BackupPlan` location against the source cluster's region (a plan in the same single region shares a regional failure domain; check for a secondary cross-region or cross-project `BackupPlan`). For Velero, verify `BackupStorageLocation` bucket region is multi-region/dual-region or paired with a second-region location.                                                    | `warning` (or `critical` for prod/tier-1 when `require_cross_region: true`).                                         |
| **KMS / CMEK encryption**      | Backup for GKE `backupConfig.encryptionKey.gcpKmsEncryptionKey` (Velero bucket KMS key / encryption).                                                                                                                                                                                                                                                                                                    | `warning` when missing and `require_cmek: true`.                                                                     |
| **Retention and immutability** | `retentionPolicy.backupRetainDays` (and `backupDeleteLockDays` / `locked` when immutability is required).                                                                                                                                                                                                                                                                                                | `warning` if `0` or unset.                                                                                           |

## 3. Exact Remediation Flags and IaC

Deliver changes as repo-native Terraform (`google_gke_backup_backup_plan`, `google_container_cluster`), Config Connector (`ContainerCluster.spec.addonsConfig.gkeBackupAgentConfig.enabled: true`), or Velero GitOps manifests. **NOT EXECUTED - Operator Reference Only** (never execute these mutating `gcloud` commands directly; include exact flags only when handing commands to an operator):

- Enable add-on: `gcloud container clusters update <cluster> --location=<location> --update-addons=BackupRestore=ENABLED` (slow background control-plane update; never poll in a loop).
- Create Backup for GKE plan:
  ```bash
  gcloud beta container backup-restore backup-plans create <plan-name> \
    --project=<project> \
    --location=<backup-region> \
    --cluster=projects/<project>/locations/<cluster-location>/clusters/<cluster> \
    --selected-namespaces=<ns1>,<ns2> \
    --include-volume-data \
    --include-secrets \
    --backup-retain-days=30 \
    --cron-schedule="0 2 * * *" \
    --encryption-key=projects/<project>/locations/<backup-region>/keyRings/<ring>/cryptoKeys/<key>
  ```
  (Alternatively pass `--target-rpo-minutes=<minutes>` instead of `--cron-schedule` for smart scheduling. Prefer `--selected-namespaces` over `--all-namespaces` where possible.)

## 4. Isolated Ephemeral Restore-Drill PR / Plan

Start with a retained successful backup covering the source namespace, each required PVC and the configuration needed to boot. Compare the plan's `includeVolumeData` and `includeSecrets` flags with the selected backup's reported coverage. Inspect metadata only, never Secret payloads. A new disk clone does not test recovery from that backup. If any prerequisite is unknown, name it and make the rehearsal conditional. Plan only, never execute:

1. **Isolated throwaway target**: restore into a dedicated throwaway namespace (for example `dr-drill-<source-ns>-<yyyymmdd>`) via namespace mapping/substitution rules, or into a dedicated non-production cluster. Never target the live production namespace.
2. **Safe conflict policies**:
   - Backup for GKE: `clusterResourceConflictPolicy: USE_EXISTING_VERSION` (`--cluster-resource-conflict-policy=use-existing-version`) and `namespacedResourceRestoreMode: FAIL_ON_CONFLICT` (`--namespaced-resource-restore-mode=fail-on-conflict`). Also set `volumeDataRestorePolicy: RESTORE_VOLUME_DATA_FROM_BACKUP`.
   - Velero: `namespaceMapping: {<source-ns>: dr-drill-<source-ns>-<yyyymmdd>}`, `existingResourcePolicy: none`, `restorePVs: true`.
3. **Side-effect isolation**: suspend `CronJob`s (`spec.suspend: true`), strip or rewrite external `Ingress`/`HTTPRoute`/DNS hosts and webhook configs via substitution rules, and attach a default-deny egress `NetworkPolicy` (if supported) so the drill workload cannot emit duplicate external traffic or mutate external queues.
4. **Verification steps**: confirm each restored PVC is a separate copy, `Bound` and mounted at the expected path. Verify Pod readiness, data integrity across volumes and local health without live traffic. Record observed RPO and RTO timestamps in the drill log / `agentic.ledger`.
5. **Explicit cleanup**: include the post-drill teardown steps (delete the temporary `Restore` object, delete the throwaway namespace `dr-drill-<source-ns>-<yyyymmdd>`, and confirm restored temporary PVCs/disks with `Retain` reclaim policy are removed) with a bounded TTL so drill capacity does not linger.
