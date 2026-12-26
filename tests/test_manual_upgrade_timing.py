"""A manual upgrade's scheduling exception is not an operation start guarantee."""

import re
import unittest
from pathlib import Path


REFERENCE = (
    Path(__file__).resolve().parents[1]
    / "agents/platform/capabilities/maintenance-policy-precedence/references/maintenance-precedence.md"
)
START_PROMISE = r"\b(?:starts|begins|(?:will|and) (?:start|begin)) (?:immediately|right away|at once)\b"


class ManualUpgradeTimingTest(unittest.TestCase):
    def test_manual_rule_separates_policy_from_execution(self):
        paragraphs = re.split(r"\n(?=\d+\. |\n)", REFERENCE.read_text().lower())
        (rule,) = [p for p in paragraphs if re.match(r"\d+\. \*\*manual", p)]
        self.assertNotRegex(rule, START_PROMISE)
        self.assertIn("window", rule)
        self.assertIn("exclusion", rule)
        self.assertRegex(rule, r"bypass|not (?:defer|queue|hold)|need not wait")
        self.assertRegex(rule, r"(?:offered|available|eligible|target) version")
        self.assertRegex(rule, r"(?:conflicting|ongoing|active|in-flight|concurrent) operations?")
