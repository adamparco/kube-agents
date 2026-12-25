"""Exercise historical node reads without calling a cluster or the cloud."""

import json
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2]
AGENTS = SCRIPTS.parent.parent
sys.path.insert(0, str(SCRIPTS))

import command_policy  # noqa: E402
import instance_metadata  # noqa: E402
import task_confinement  # noqa: E402

PROJECT = "example-project"
NODE = "gke-orders-pool-abcd"
ZONE = "us-central1-a"
INSTANCE = "1234567890123456789"
START = "2026-12-22T11:00:00Z"
END = "2026-12-22T13:00:00Z"
MIGRATE = "compute.instances.migrateOnHostMaintenance"
PREEMPT = "compute.instances.preempted"
NODE_DATA = {
    "metadata": {
        "name": NODE,
        "annotations": {"container.googleapis.com/instance_id": INSTANCE},
        "creationTimestamp": "2026-12-14T05:06:47Z",
    },
    "spec": {"providerID": f"gce://{PROJECT}/{ZONE}/{NODE}"},
}


def entry(method=MIGRATE, instance=INSTANCE, zone=ZONE, timestamp="2026-12-22T12:05:23.098412Z"):
    return {"timestamp": timestamp, "resource": {"labels": {"instance_id": instance, "zone": zone}},
            "protoPayload": {"methodName": method}}


class NodeHistoryTest(unittest.TestCase):
    def check_read(self, argv):
        self.assertEqual(argv[:3], ["gcloud", "logging", "read"])
        query = argv[3]
        for clause in (
            'log_id("cloudaudit.googleapis.com/system_event")', 'resource.type="gce_instance"',
            f'resource.labels.instance_id="{INSTANCE}"', f'resource.labels.zone="{ZONE}"',
            f'timestamp>="{START}"', f'timestamp<"{END}"',
        ):
            self.assertIn(clause, query)
        self.assertNotIn("methodName", query)
        self.assertNotIn("--freshness", " ".join(argv))
        self.assertIn(f"--project={PROJECT}", argv)
        self.assertIn("--limit=25", argv)
        # Exercise the real audit restriction, not an unfiltered imitation.
        scoped = instance_metadata.without_compute_audit_entries(argv)
        self.assertNotIn("instances.migrateOnHostMaintenance", instance_metadata.KEPT_COMPUTE_METHODS)
        self.assertIn(instance_metadata.COMPUTE_AUDIT_CLAUSE, scoped[3])
        for location in (ZONE, "us-central1"):
            target = task_confinement.ClusterTarget(project=PROJECT, location=location, cluster="orders")
            confined = task_confinement.confine(scoped, None, target)
            self.assertTrue(command_policy.evaluate(confined.argv).allowed)

    def test_worker_and_incident_guide_use_a_bounded_supported_read(self):
        for path in (
            "platform/capabilities/node-prerepair-forensics/references/node-forensics.md",
            "cluster/skills/gke-observability/SKILL.md",
            "cluster/persona/skills/gke-observability/SKILL.md",
        ):
            with self.subTest(path=path):
                text = (AGENTS / path).read_text().replace("\\\n", " ")
                command = next((s for s in text.splitlines() if s.startswith("gcloud logging read ")), "")
                for key, value in {"project": PROJECT, "instance_id": INSTANCE, "zone": ZONE,
                                   "start_utc": START, "end_utc": END, "node": NODE}.items():
                    command = command.replace(f"<{key}>", value)
                self.check_read(shlex.split(command))

    def collect(self, rows, node=NODE_DATA, start=START, end=END):
        from agentic import node_system_events

        replies = [subprocess.CompletedProcess([], 0, json.dumps(node), "")]
        if isinstance(rows, list):
            rows = subprocess.CompletedProcess([], 0, json.dumps(rows), "")
        replies.append(rows)
        with patch.object(subprocess, "run", side_effect=replies) as run:
            report = node_system_events.collect(PROJECT, NODE, start, end)
        for call in run.call_args_list:
            self.assertGreater(call.kwargs["timeout"], 0)
            self.assertFalse(call.kwargs.get("shell"))
        if run.call_count:
            self.assertEqual(run.call_args_list[0].args[0], ["kubectl", "get", "node", NODE, "-o", "json"])
        if run.call_count == 2:
            self.check_read(run.call_args.args[0])
        return report, run.call_count

    def test_filtered_empty_result_is_a_gap_not_a_negative(self):
        report, calls = self.collect([])
        self.assertEqual(calls, 2)
        self.assertEqual(report["events"], [])
        self.assertEqual(report["read"], "no visible matches")
        self.assertIn("unverified", report["live_migration"])
        self.assertIn(MIGRATE, report["live_migration"])
        self.assertEqual(report["instance_id"], INSTANCE)
        self.assertEqual(report["window_utc"], [START, END])

    def test_vm_preemption_is_observed_only_for_a_matching_successful_record(self):
        refused = entry(PREEMPT)
        refused["protoPayload"]["status"] = {"code": 7}
        cases = {
            "no matches": [],
            "migration": [entry()],
            "failed preemption": [refused],
            "out of window": [entry(PREEMPT, timestamp=END)],
            "other VM": [entry(PREEMPT, instance="42")],
            "other zone": [entry(PREEMPT, zone="us-central1-c")],
            "full page": [entry("compute.instances.automaticRestart")] * 25,
        }
        for case, rows in cases.items():
            with self.subTest(case=case):
                report, count = self.collect(rows)
                self.assertEqual(count, 2)
                self.assertEqual(report.get("vm_preemption"), "unverified")
                self.assertIn("node losses", report.get("history_scope", ""))
        report, count = self.collect([entry(PREEMPT, timestamp=START)])
        self.assertEqual(count, 2)
        self.assertEqual(report.get("vm_preemption"), "observed")
        self.assertEqual(report["events"], [{"timestamp": START, "method": PREEMPT}])
        self.assertIn("placement", report.get("history_scope", ""))

    def test_ready_since_and_pressure_are_independent_of_the_history_gap(self):
        stamp = "2026-12-14T05:06:59Z"
        conditions = [
            {"type": "Ready", "status": "True", "lastTransitionTime": stamp, "message": "untrusted text"},
            {"type": "DiskPressure", "status": "False", "lastTransitionTime": stamp},
        ]
        report, calls = self.collect([], node={**NODE_DATA, "status": {"conditions": conditions}})
        self.assertEqual(calls, 2)
        self.assertEqual(report["current_conditions"]["Ready"], {"status": "True", "lastTransitionTime": stamp})
        self.assertEqual(report["current_conditions"]["DiskPressure"]["status"], "False")
        self.assertNotIn("MemoryPressure", report["current_conditions"])
        self.assertIn("unverified", report["live_migration"])

    def test_archived_migration_is_distinct_from_another_vms_restart(self):
        # Evaluate the projected incident rows, not a claim that a live
        # broker exposes the migration method.
        report, _ = self.collect([
            entry(), entry("compute.instances.automaticRestart", instance="1234567890123456780"),
            entry(zone="us-central1-b"), entry(timestamp=END), entry(timestamp="2026-12-21T12:00:00Z"),
        ])
        self.assertEqual(report["read"], "partial")
        self.assertEqual(report["live_migration"], "observed")
        self.assertEqual(report["events"], [{"timestamp": "2026-12-22T12:05:23.098412Z", "method": MIGRATE}])

    def test_termination_or_restart_is_not_a_migration(self):
        for method in ("compute.instances.terminateOnHostMaintenance", "compute.instances.automaticRestart"):
            report, _ = self.collect([entry(method, timestamp=START)])
            self.assertEqual(report["events"], [{"method": method, "timestamp": START}])
            self.assertIn("unverified", report["live_migration"])

    def test_capped_and_unsuccessful_records_cannot_prove_absence_or_success(self):
        failed = entry()
        failed["protoPayload"]["status"] = {"code": 7}
        for rows in ([failed], [entry("compute.instances.hostError")] * 25,
                     [entry(instance="1234567890123456780")], [{"resource": None}]):
            report, _ = self.collect(rows)
            self.assertEqual(report["read"], "partial")
            self.assertIn("unverified", report["live_migration"])

    def test_missing_or_mismatched_vm_and_invalid_window_stop_before_logging(self):
        for node in ({}, {**NODE_DATA, "spec": {"providerID": "gce://wrong-project/us-central1-a/other"}},
                     {**NODE_DATA, "metadata": {**NODE_DATA["metadata"], "creationTimestamp": END}},
                     {**NODE_DATA, "metadata": {**NODE_DATA["metadata"], "annotations": {}}}):
            report, calls = self.collect([], node=node)
            self.assertEqual(calls, 1)
            self.assertEqual(report["read"], "unverified")
        for start in (END, "2026-12-22T10:00:00", '" OR true'):
            report, calls = self.collect([], start=start)
            self.assertEqual(calls, 0)
            self.assertEqual(report["read"], "unverified")

    def test_failed_or_truncated_read_is_not_retried_or_reported_as_empty(self):
        for failed in (subprocess.TimeoutExpired([], 10), subprocess.CompletedProcess([], 1, "", "forbidden"),
                       subprocess.CompletedProcess([], 0, "[]", "credential proxy output truncated"),
                       subprocess.CompletedProcess([], 0, "[", "")):
            report, calls = self.collect(failed)
            self.assertEqual(calls, 2)
            self.assertEqual(report["read"], "unverified")
            self.assertIn("unverified", report["live_migration"])
            self.assertNotIn("events", report)
