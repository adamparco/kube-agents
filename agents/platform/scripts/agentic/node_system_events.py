"""Read a single GKE node and its broker-visible GCE System Events, once."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime

NODE_GET = ("kubectl", "get", "node")
JSON_OUTPUT = ("-o", "json")
LOG_READ = ("gcloud", "logging", "read")
READ_TIMEOUT_SECONDS = 30
EVENT_LIMIT = 25
JSON_INDENT = 2
ARGUMENTS = ("project", "node", "start", "end")
NODE_CONDITIONS = frozenset({"Ready", "MemoryPressure", "DiskPressure", "PIDPressure", "KernelDeadlock"})
CONDITION_VALUES = ("True", "False", "Unknown")
SYSTEM_EVENTS = (
    'log_id("cloudaudit.googleapis.com/system_event") AND resource.type="gce_instance" '
    'AND resource.labels.instance_id="{instance_id}" AND resource.labels.zone="{zone}" '
    'AND timestamp>="{start}" AND timestamp<"{end}"'
)
EVENT_FIELDS = "--format=json(timestamp,resource.labels.instance_id,resource.labels.zone,protoPayload.methodName,protoPayload.status.code)"
INSTANCE_ANNOTATION = "container.googleapis.com/instance_id"
NAME = re.compile(r"[a-z][a-z0-9-]{0,62}")
INSTANCE_ID = re.compile(r"[0-9]{1,20}")
UTC_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z")
INSTANCE_METHOD = re.compile(r"compute\.instances\.[A-Za-z0-9.]{1,80}")
PREEMPTION = "compute.instances.preempted"
VM_PREEMPTION = "vm_preemption"
HISTORY_SCOPE = (
    "One VM and UTC window only. Bounded records cannot rule out node losses. "
    "Spot attribution also requires this VM's pool and provisioning model at the time of placement."
)
MIGRATION = "compute.instances.migrateOnHostMaintenance"
MIGRATION_GAP = (
    f"unverified: the broker filters {MIGRATION}; use an approved incident record covering "
    "this instance, zone and UTC window that includes this method"
)
INVALID_SCOPE = "Need a project, node and increasing UTC timestamps ending in Z."
IDENTITY_GAP = "Need the incident VM's exact project, zone, instance ID and node lifetime."
READ_GAP = "Read failed, timed out or returned incomplete data. Do not retry a refused read."
UNVERIFIED = "unverified"
PARTIAL = "partial"
OBSERVED = "observed"
NO_MATCH = "no visible matches"


def _utc(value: str) -> datetime:
    if not UTC_TIMESTAMP.fullmatch(value):
        raise ValueError(INVALID_SCOPE)
    return datetime.fromisoformat(value)


def _read(argv: list[str]):
    reply = subprocess.run(argv, capture_output=True, text=True, timeout=READ_TIMEOUT_SECONDS, check=False)
    if reply.returncode or reply.stderr.strip():
        raise ValueError(READ_GAP)
    return json.loads(reply.stdout)


def _current_conditions(node: dict) -> dict:
    """Expose current health, not messages or an inference about uptime."""
    result = {}
    for condition in node.get("status", {}).get("conditions", []):
        kind = condition.get("type")
        if kind not in NODE_CONDITIONS or condition.get("status") not in CONDITION_VALUES:
            continue
        result[kind] = {"status": condition["status"]}
        transition = condition.get("lastTransitionTime")
        if isinstance(transition, str) and UTC_TIMESTAMP.fullmatch(transition):
            result[kind]["lastTransitionTime"] = transition
    return result


def collect(project: str, node: str, start: str, end: str) -> dict:
    """Bound the read to one VM lifetime. An empty filtered stream isn't a negative."""
    report = {
        "project": project, "node": node, "window_utc": [start, end],
        "read": UNVERIFIED, "live_migration": MIGRATION_GAP, "gap": INVALID_SCOPE,
        VM_PREEMPTION: UNVERIFIED, "history_scope": HISTORY_SCOPE,
    }
    try:
        begin, stop = _utc(start), _utc(end)
        if not NAME.fullmatch(project) or not NAME.fullmatch(node) or begin >= stop:
            return report
        report["gap"] = READ_GAP
        obj = _read([*NODE_GET, node, *JSON_OUTPUT])
        report["gap"] = IDENTITY_GAP
        meta = obj["metadata"]
        if meta["name"] != node:
            return report
        report["current_conditions"] = _current_conditions(obj)
        instance = meta["annotations"][INSTANCE_ANNOTATION]
        provider = obj["spec"]["providerID"]
        zone = provider.split("/")[3]
        if (
            not NAME.fullmatch(zone) or not INSTANCE_ID.fullmatch(instance)
            or provider != f"gce://{project}/{zone}/{node}"
            or _utc(meta["creationTimestamp"]) > begin
        ):
            return report
        report.update(instance_id=instance, zone=zone, node_created=meta["creationTimestamp"])
        query = SYSTEM_EVENTS.format(instance_id=instance, zone=zone, start=start, end=end)
        report["gap"] = READ_GAP
        rows = _read([*LOG_READ, query, f"--project={project}", f"--limit={EVENT_LIMIT}", EVENT_FIELDS])
        if not isinstance(rows, list):
            return report
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OSError, subprocess.TimeoutExpired):
        return report

    events = []
    for row in rows[:EVENT_LIMIT]:
        try:
            labels = row["resource"]["labels"]
            payload = row["protoPayload"]
            method = payload["methodName"]
            if (
                labels["instance_id"] != instance or labels["zone"] != zone
                or not begin <= _utc(row["timestamp"]) < stop
                or not INSTANCE_METHOD.fullmatch(method) or payload.get("status", {}).get("code", 0) != 0
            ):
                continue
            events.append({"timestamp": row["timestamp"], "method": method})
            if method == MIGRATION:
                report["live_migration"] = OBSERVED
            elif method == PREEMPTION:
                report[VM_PREEMPTION] = OBSERVED
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    del report["gap"]
    report["events"] = events
    report["read"] = OBSERVED if events else NO_MATCH
    if len(rows) >= EVENT_LIMIT or len(events) != len(rows):
        report["read"] = PARTIAL
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ARGUMENTS:
        parser.add_argument(arg)
    report = collect(**vars(parser.parse_args()))
    print(json.dumps(report, indent=JSON_INDENT))
    return int(report["read"] == UNVERIFIED)


if __name__ == "__main__":
    sys.exit(main())
