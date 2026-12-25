"""The documented cluster reads must actually request the facts the advice needs."""

import re
import unittest
from pathlib import Path


PLATFORM = Path(__file__).resolve().parents[1] / "agents" / "platform"
BACKUP = "capabilities/backup-dr-readiness/references/backup-dr.md"
ADVISORY = "capabilities/ad-hoc-advisory-impact/references/advisory-triage.md"
IMPACT = "skills/impact-advisor/SKILL.md"


class AdvisoryClusterReadTest(unittest.TestCase):
    def assert_projection(self, path, verb, required):
        # Inspect commands, not an adjacent mention of the field in prose.
        text = (PLATFORM / path).read_text().replace("\\\n", " ")
        projections = re.findall(
            rf"gcloud container clusters {verb}\b[^`\n]*?--format=['\"]?json\(([^)]+)\)",
            text,
        )
        self.assertTrue(projections, f"{path}: no projected clusters {verb} command")
        for projection in projections:
            fields = {field.strip() for field in projection.split(",")}
            self.assertFalse(required - fields, f"{path}: missing {required - fields} in {projection}")

    def test_agent_status_projects_the_full_addons_parent(self):
        for verb in ("list", "describe"):
            with self.subTest(verb=verb):
                self.assert_projection(BACKUP, verb, {"name", "location", "addonsConfig"})

    def test_cluster_nap_is_not_the_pool_autoscaler(self):
        for path in (ADVISORY, IMPACT):
            with self.subTest(path=path):
                self.assert_projection(
                    path,
                    "list",
                    {"name", "location", "currentMasterVersion", "autoscaling.enableNodeAutoprovisioning", "nodePools"},
                )
