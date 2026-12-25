"""The native worker can run the same scoped storage comparison as the sandbox."""

from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKER_DEST = "/opt/kube-agents/storage/scripts/"


class StorageDelivery(unittest.TestCase):
    def test_both_cluster_routes_reach_the_named_pod_collector(self):
        for prompt, root in (
            ("agents/cluster/persona/instructions.md", WORKER_DEST),
            ("agents/cluster/SOUL.md", "/opt/data/scripts/"),
        ):
            self.assertIn(f"{root}audit_storage.py --namespace <ns> --pod <pod>", (ROOT / prompt).read_text())

    def test_worker_imports_from_the_dockerfile_closure(self):
        dockerfile = (ROOT / "a2a/Dockerfile.worker").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            for line in re.sub(r"\\\n\s*", " ", dockerfile).splitlines():
                words = line.split()
                if words[:1] == ["COPY"] and words[-1] == WORKER_DEST:
                    for source in words[1:-1]:
                        if not source.startswith("--"):
                            shutil.copy(ROOT / source, tmp)
            self.assertTrue((Path(tmp) / "audit_storage.py").is_file())
            result = subprocess.run(
                [sys.executable, "-sE", "-B", "audit_storage.py", "--help"],
                cwd=tmp, text=True, capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--pod", result.stdout)
