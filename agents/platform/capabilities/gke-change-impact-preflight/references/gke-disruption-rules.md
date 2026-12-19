# GKE Disruption Rules (Terraform, OpenTofu, KCC, and gcloud)

Use these rules alongside `agentic.verify render`, `agentic.verify preflight`, `agentic.fleet_query knowledge --kind tf-schema|crd-schema`, and (when available) `developer_knowledge` or `gke` MCP.

## 1. Classification Order and Fail-Closed Rules

Combine verdicts with precedence `in-place` < `drain` < `unknown` < `node-recreate` < `forces-new`. Always keep `unknown` called out alongside worse verdicts in mixed PRs.

- **Unrecognized resource type or custom provider:** return `unknown`. Never infer `in-place` from naming (for example a custom `description` or `tags` field on an unrecognized provider).
- **Unrecognized attribute on a known GKE resource:** return `unknown` unless verified via `--provider-schema`, `--plan-json`, CRD schema, or `developer_knowledge` / `gke` MCP.
- **Terraform resource deletion:** `forces-new` (destructive; note whether a cluster or node pool is deleted).
- **Terraform pure resource addition without `--plan-json`:** `agentic.verify render` returns `unknown` (`supported: false`) because dependencies, provider defaults, and existing state are unverified without a plan. Report `unknown` unless a verified plan JSON is supplied.
- **Inline `node_config` on `google_container_cluster`:** flag as high risk; changing inline `node_config` on the cluster resource can force replacement of the cluster depending on provider version. Confirm via `tofu show -json` / provider schema and prefer separate `google_container_node_pool` resources with `remove_default_node_pool = true`.

## 2. Cluster Resources (`google_container_cluster` / KCC `ContainerCluster`)

KCC (`container.cnrm.cloud.google.com/*`) converts camelCase keys to snake_case and `*Ref` fields (`networkRef` -> `network`, `subnetworkRef` -> `subnetwork`, `projectRef` -> `project`). Note that KCC rejects immutable field edits during reconciliation instead of silently deleting the live cluster, so changing an immutable field still requires creating a replacement cluster (or explicit `cnrm.cloud.google.com/deletion-policy: abandon` + recreate) -> classify as `forces-new` (cluster replacement) and note the KCC reconciliation behavior.

| Disruption | Attributes (Terraform / KCC) | Notes |
| --- | --- | --- |
| `forces-new` (cluster replacement) | `name`, `location` (`region`, `zone`), `project` (`projectRef`), `network` (`networkRef`), `subnetwork` (`subnetworkRef`), `networking_mode`, `datapath_provider`, `enable_autopilot`, `cluster_ipv4_cidr`, `ip_allocation_policy`, `private_cluster_config.enable_private_nodes`, `private_cluster_config.enable_private_endpoint`, `private_cluster_config.master_ipv4_cidr_block`, `private_cluster_config.private_endpoint_subnetwork`, `default_max_pods_per_node`, `enable_kubernetes_alpha`, `enable_tpu`, `enable_legacy_abac`, `enable_shielded_nodes`, `enable_intranode_visibility`, `enable_l4_ilb_subsetting`, `dns_config.cluster_dns`, `dns_config.cluster_dns_scope`, `dns_config.cluster_dns_domain`, `initial_node_count`, `remove_default_node_pool` | Destroys and recreates the entire cluster in Terraform (unless `deletion_protection = true` blocks apply). Verify exact provider `force_new` behavior when toggling optional networking or private cluster subfields. |
| `drain` | `min_master_version`, `node_locations` | `min_master_version` upgrades the control plane (brief API server downtime on zonal clusters; HA on regional clusters; may follow with node upgrades). Removing a zone from `node_locations` drains nodes in that zone. |
| `in-place` | `description`, `resource_labels`, `maintenance_policy`, `release_channel`, `master_authorized_networks_config`, `notification_config`, `logging_config`, `monitoring_config`, `addons_config`, `cost_management_config`, `cluster_autoscaling`, `deletion_protection`, `vertical_pod_autoscaling`, `binary_authorization`, `gateway_api_config`, `security_posture_config`, `fleet`, `network_policy`, `workload_identity_config`, `database_encryption`, `identity_service_config`, `mesh_certificates`, `default_snat_status`, `service_external_ips_config`, `protect_config`, `enterprise_config` | Does not replace the cluster or recreate nodes. Still note operational side effects (for example omitting an operator or CI CIDR from `master_authorized_networks_config` blocks API access; toggling addons may restart system pods; enabling `workload_identity_config` is a prerequisite before setting node pools to `GKE_METADATA`). |

## 3. Node Pool Resources (`google_container_node_pool` / KCC `ContainerNodePool`)

Always distinguish **node-pool replacement** (`forces-new` on a node pool) from **cluster replacement** (`forces-new` on a cluster). KCC maps `clusterRef` -> `cluster`, `serviceAccountRef` -> `service_account`, and `bootDiskKmsCryptoKeyRef` -> `boot_disk_kms_key`.

| Disruption | Attributes (Terraform / KCC under `node_config` or `spec.nodeConfig` unless top-level) | Notes |
| --- | --- | --- |
| `forces-new` (node-pool replacement) | `name`, `name_prefix`, `location`, `cluster` (`clusterRef`), `project` (`projectRef`), `initial_node_count` | Replaces the node pool itself, not the cluster. Check for `lifecycle { ignore_changes = [initial_node_count] }` and `create_before_destroy = true` with `name_prefix`. |
| `node-recreate` | `machine_type` (`machineType`), `image_type` (`imageType`), `disk_type` (`diskType`), `disk_size_gb` (`diskSizeGb`), `local_ssd_count`, `workload_metadata_config` (`workloadMetadataConfig`), `service_account` (`serviceAccountRef`), `oauth_scopes`, `preemptible`, `spot`, `gvnic`, `gcfs_config`, `shielded_instance_config`, `sandbox_config`, `boot_disk_kms_key`, `guest_accelerator`, `linux_node_config`, `kubelet_config`, `max_pods_per_node`, `ephemeral_storage_local_ssd_config`, `reservation_affinity`, `sole_tenant_config`, `node_group`, `min_cpu_platform`, `boot_disk`, `secondary_boot_disks`, `fast_socket`, `confidential_nodes`, `enable_confidential_storage` | Recreates existing node VMs, evicts pods, and wipes ephemeral storage (`emptyDir`, local SSDs, container layers). Depending on Terraform provider version, some fields delegate to GKE's surge/blue-green upgrade while others are `ForceNew` (destroy + recreate pool). Check `tofu providers schema -json` or `tofu show -json` to confirm. |
| `drain` | `version`, `node_version`, `node_count`, `node_locations`, `taint`, `upgrade_settings`, `placement_policy`, `queued_provisioning` | Version upgrades and zone removals drain nodes. Scaling `node_count` down drains removed nodes; scaling up is `in-place` (verify IP/GCE quota). `NoExecute` taints evict non-tolerating pods. |
| `in-place` | `autoscaling`, `management` (`auto_repair`, `auto_upgrade`), `labels`, `tags`, `metadata`, `resource_labels`, `resource_manager_tags` | Lowering `autoscaling.max_node_count` below current nodes drains excess nodes. Changing `tags` can alter VPC firewall or Cloud NAT matching immediately. |

## 4. `gcloud container` Commands

Never run the proposed mutating command. Parse every flag, check live state if a cluster is named, and note that manual `gcloud` commands bypass recurring maintenance windows and maintenance exclusions.

- **`gcloud container node-pools update`**
  - `--enable-gvnic` / `--no-enable-gvnic`: **`node-recreate`**. Requires re-creation of nodes via node-pool upgrade strategy (surge or blue-green) or a new node pool; requires a compatible node OS image (COS/Ubuntu with gVNIC) and resets ephemeral local storage and active network connections on drained pods.
  - `--workload-metadata=GKE_METADATA` (or `GCE_METADATA`): **`node-recreate`** (matches conservative `agentic.verify` classification; confirm exact recreation behavior for the target GKE version via `developer_knowledge` or `gke` MCP). Prerequisite: Workload Identity Federation for GKE (`--workload-pool`) must already be enabled on the cluster. Behavior risk: pods still calling the Compute Engine metadata server lose node-level service account access until bound to a Kubernetes ServiceAccount.
  - `--machine-type`, `--disk-type`, `--disk-size`, `--enable-image-streaming`, `--enable-private-nodes`, `--system-config-from-file`: **`node-recreate`** via the pool's configured surge or blue-green upgrade strategy (check quota and PDBs).
  - `--node-taints`: **`drain`** if adding `NoExecute` without matching pod tolerations; otherwise scheduling-only (`in-place`).
  - `--enable-autoscaling` / `--min-nodes` / `--max-nodes`, `--enable-autorepair`, `--enable-autoupgrade`, `--labels`, `--tags`, `--node-drain-grace-period-seconds`, `--max-surge-upgrade`, `--max-unavailable-upgrade`, `--enable-blue-green-upgrade`, `--enable-surge-upgrade`: **`in-place`** (note scale-down when `--max-nodes` drops below current node count, and firewall impact of `--tags`).
- **`gcloud container clusters upgrade`**
  - `--master`: updates control plane (`drain` risk on zonal clusters due to brief API downtime; HA on regional clusters; uses 2-step `emulatedVersion` soak on supported minor upgrades).
  - `--node-pool` (or without `--master`): **`node-recreate`** / **`drain`** across nodes in the target pool using surge or blue-green settings.
- **`gcloud container clusters resize`**: scale-down is **`drain`**; scale-up is **`in-place`** (verify IP and compute quota).
- **`gcloud container clusters update`**: inspect every flag individually (`--logging`, `--monitoring`, `--release-channel`, `--maintenance-window`, `--add-maintenance-exclusion`, `--workload-pool`, `--enable-master-authorized-networks` are `in-place` with operational caveats; `--enable-dataplane-v2` cannot be switched in-place on existing clusters -> `forces-new` / rejected).
- **Any unrecognized or unverified flag (including alpha/beta flags):** **`unknown`**.

## 5. Safe Staged Rollout Steps

- **`forces-new` (cluster replacement):**
  1. Confirm `deletion_protection` is enabled on the existing cluster so accidental apply is blocked.
  2. Stand up a new parallel or canary cluster with the target configuration (matching IAM, Fleet, Config Sync, DNS/Gateway/Ingress, and network routes).
  3. Deploy and validate workloads in the new cluster, then migrate state/PVs and shift traffic gradually (weighted DNS, multi-cluster Gateway, or load-balancer backend weights).
  4. Soak and verify SLOs before draining, removing `deletion_protection`, and decommissioning the old cluster.
- **`node-recreate` (or `forces-new` node pool):**
  1. Inspect live pool `upgradeSettings` (`SURGE` vs `BLUE_GREEN`, `maxSurge`, `maxUnavailable`), current node count, and GCE CPU/disk/IP quota (blue-green needs up to 2x node capacity temporarily; surge needs `maxSurge` extra nodes per zone).
  2. Audit `PodDisruptionBudget` objects targeting the pool (a blocking PDB stalls each node drain for up to 1 hour in GKE before forced eviction) and check stateful/ephemeral local storage (`emptyDir`, local SSD).
  3. Validate first on a canary cluster or a small canary node pool.
  4. Roll out using either:
     - **Parallel (manual blue-green) node pool:** create the new pool, schedule/verify canary pods, cordon and drain old nodes in batches, soak, then delete the old pool.
     - **Managed `BLUE_GREEN` upgrade:** set `batch_node_count` or `batch_percent`, `batch_soak_duration`, and `node_pool_soak_duration` so you can roll back before deleting the blue pool.
     - **Managed `SURGE` upgrade:** set `max_surge >= 1` and `max_unavailable = 0` to keep full cluster capacity while draining one or a few nodes at a time.
  5. For Terraform `ForceNew` node-pool fields, use `name_prefix` plus `lifecycle { create_before_destroy = true }` so Terraform creates the replacement pool before destroying the old one (never destroy-then-create with active workloads).
- **`drain`:** confirm PDBs permit at least one disruption, verify `preStop` hooks and `terminationGracePeriodSeconds`, verify scheduling headroom, and execute inside the cluster's maintenance window.
- **`unknown`:** block merge/execution until missing schema or plan evidence is supplied (`tofu providers schema -json`, `tofu plan -out=tfplan && tofu show -json tfplan`, or `kubectl explain <kind>.spec.<field>`).
