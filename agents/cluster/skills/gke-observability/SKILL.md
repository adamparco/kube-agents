---
name: gke-observability
description: Workflows for setting up and auditing observability (logging, monitoring, tracing) on GKE.
---

# GKE Observability Skill

This skill provides workflows for ensuring your GKE cluster and workloads have adequate observability for production use.

> You are read-only: each change below is a proposal you report with your findings, never a command you run.

## Workflows

### Historical node events and replacement decisions

Read supplied incident records first. Use the requested UTC window `[start, end)` with RFC3339 bounds ending in `Z`. For “around” a time, state the assumed hour either side. If live reads are allowed and needed, use these reads once unless the node history collector already made them:

```bash
kubectl get node <node> -o json
```

Check `spec.providerID` (`gce://project/zone/node`) against the target. Use the numeric `container.googleapis.com/instance_id` annotation as a string. If the node was created after the window began or identity is missing, request the historical VM mapping rather than guessing from the node name. Otherwise check the System Event stream, not just Kubernetes events, error logs or GKE operations:

```bash
gcloud logging read 'log_id("cloudaudit.googleapis.com/system_event") AND resource.type="gce_instance" AND resource.labels.instance_id="<instance_id>" AND resource.labels.zone="<zone>" AND timestamp>="<start_utc>" AND timestamp<"<end_utc>"' --project=<project> --limit=25 --format='json(timestamp,resource.labels.instance_id,resource.labels.zone,protoPayload.methodName,protoPayload.status.code)'
```

- Cite the exact UTC timestamp and successful method for the matching VM only. `compute.instances.migrateOnHostMaintenance` is live migration, not a reboot or replacement. Distinguish `terminateOnHostMaintenance`, `automaticRestart`, preemption and repair.
- The broker filters the migration method. Even a successful empty read means no **visible** matches, not no maintenance. Report migration as unverified unless a matching record is available. A refusal, timeout, malformed result or 25 rows also limits coverage. Never retry a refused read. Request an approved incident System Event extract including the migration method for that project, zone, instance ID and window to resolve the gap.
- Assess replacement separately from current Ready, pressure and repair signals. Migration alone does not require replacement. Node creation, Ready transition and a future maintenance plan (or none reported) do not establish uninterrupted uptime or rule out past maintenance.

### 1. Audit Cluster Observability

Check if Cloud Logging and Cloud Monitoring are enabled on the cluster.

**Command:**

```bash
gcloud container clusters describe <cluster-name> --region <region> --project <project-id> --format="json(loggingConfig, monitoringConfig)"
```

Look for `loggingService` and `monitoringService` to be set to something other than `none` (usually `logging.googleapis.com/kubernetes` and `monitoring.googleapis.com/kubernetes`).

### 2. Enable Managed Service for Prometheus

Google Cloud Managed Service for Prometheus is the recommended way to collect metrics from your applications.

**To enable:** propose turning on Managed Service for Prometheus (Config
Connector `ContainerCluster` field `spec.monitoringConfig.managedPrometheus.enabled: true`).

**Verify installation:**

```bash
kubectl get pods -n gmp-system
```

### 3. Workload Logging Verification

Ensure your workloads are logging to standard output, which Cloud Logging collects automatically.

**Check workload logs:**

```bash
kubectl logs <pod-name> -n <namespace>
```

Ensure logs are in a structured format (like JSON) if possible, for easier querying.

### 4. Dashboards and Alerts

Recommend creating dashboards in Cloud Monitoring for key metrics:

- CPU Utilization
- Memory Utilization
- Request Latency
- Error Rate

Set up alerting policies for critical thresholds.

### 5. Distributed Tracing

Enable distributed tracing to track requests across microservices.

- **Action**: Recommend using **OpenTelemetry** in the application to send traces to **Cloud Trace**.
- **Benefit**: Helps identify latency bottlenecks in distributed systems.

### 6. Continuous Profiling

Use continuous profiling to analyze application performance in production with low overhead.

- **Action**: Recommend integrating the **Cloud Profiler** agent in your application code.
- **Benefit**: Helps identify CPU and memory-consuming functions in production.

### 7. Querying Logs with LQL

Use Logging Query Language (LQL) in Cloud Logging to find specific logs.

**Example LQL Queries:**

- Find error logs for a specific container:
  ```text
  resource.type="k8s_container"
  resource.labels.container_name="my-app"
  severity>=ERROR
  ```
- Find logs with a specific message:
  ```text
  resource.type="k8s_container"
  textPayload:"connection refused"
  ```

### 8. Enable Control Plane Metrics

For Standard clusters, you can enable collection of metrics from the Kubernetes API server, scheduler, and controller manager.

Propose the monitoring components `SYSTEM_COMPONENTS`, `APISERVER`,
`SCHEDULER` and `CONTROLLER_MANAGER` (Config Connector `ContainerCluster` field
`spec.monitoringConfig.enableComponents`).

### 9. Enable Dataplane V2 Observability

If using GKE Dataplane V2, you can enable advanced L4 observability.

Propose enabling Dataplane V2 observability (Config Connector
`ContainerCluster` field `spec.monitoringConfig.advancedDatapathObservabilityConfig`,
a list whose entry sets `enableMetrics: true`, plus `relayMode` for flow
observability).

This allows you to observe traffic flows and network metrics.

## Best Practices

1. **Structured Logging**: Use JSON logging in your applications to make it easier to search and analyze logs in Cloud Logging.
2. **Custom Metrics**: Use Managed Service for Prometheus to expose and collect custom application metrics.
3. **Full Pillars of Observability**: Implement Tracing and Profiling in addition to Logs and Metrics for complete visibility.
4. **Control Plane Metrics**: Enable control plane metrics (if using Standard) to monitor the health of the API server and scheduler.
