"""The two cluster runtimes can resolve the expiry pack from their baked files alone."""

from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKER_ROOT = "/opt/kube-agents/certificate-expiry/"
PACK = "cert-and-secret-expiry"


class CertificateExpiryDelivery(unittest.TestCase):
    def test_cluster_profiles_use_the_packaged_collector(self):
        for prompt, root in (
            ("agents/cluster/persona/instructions.md", WORKER_ROOT),
            ("agents/cluster/SOUL.md", "/opt/data/"),
        ):
            with self.subTest(prompt=prompt):
                self.assertIn(f"{root}scripts/audit_certificates.py --namespace", (ROOT / prompt).read_text())
        sandbox = (ROOT / "deploy/sandbox/Dockerfile").read_text()
        self.assertIn("COPY agents/platform/scripts/agentic/ /opt/defaults/scripts/agentic/", sandbox)
        self.assertIn("COPY agents/platform/capabilities/ /opt/defaults/capabilities/", sandbox)

    def test_worker_can_read_the_same_policy_in_isolation(self):
        dockerfile = (ROOT / "a2a/Dockerfile.worker").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            for line in re.sub(r"\\\n\s*", " ", dockerfile).splitlines():
                words = line.split()
                if words[:1] != ["COPY"] or not words[-1].startswith(WORKER_ROOT):
                    continue
                dest = Path(tmp) / words[-1].removeprefix(WORKER_ROOT)
                dest.mkdir(parents=True, exist_ok=True)
                for source in (s for s in words[1:-1] if not s.startswith("--")):
                    path = ROOT / source
                    if path.is_dir():
                        shutil.copytree(path, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("tests", "__pycache__"))
                    else:
                        shutil.copy(path, dest)
            policy = Path(tmp) / "capabilities" / PACK / "capability.yaml"
            self.assertTrue(policy.is_file(), "worker does not ship certificate policy")
            self.assertEqual(policy.read_bytes(), (ROOT / "agents/platform/capabilities" / PACK / policy.name).read_bytes())
            cmd = (
                'import sys; sys.path.insert(0, "scripts"); import audit_certificates as audit; '
                'print(audit.load_expiry_policy().critical_days)'
            )
            result = subprocess.run([sys.executable, "-I", "-B", "-c", cmd], cwd=tmp, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "7")
