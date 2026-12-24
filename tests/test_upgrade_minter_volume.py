"""Offline tests for recovering an SSA upgrade with a co-owned legacy volume."""

import contextlib
from copy import deepcopy
import io
import json
import pathlib
import re
import shutil
import subprocess
import unittest
from unittest.mock import patch


_ROOT = pathlib.Path(__file__).resolve().parents[1]
_NAME = "github-token-minter"
_BASE = f"{_NAME}-config"
_VOLUME_PATH = "/spec/template/spec/volumes/1"
_LEGACY = {"name": "config-volume", "configMap": {"name": _BASE, "defaultMode": 420}}
_LABELS = {"app.kubernetes.io/part-of": "kube-agents", "app.kubernetes.io/instance": "example"}


def _pod(deploy):
    return deploy["spec"]["template"]["spec"]


class MinterVolumeMigration(unittest.TestCase):
    def setUp(self):
        self.context = "test"
        self.namespace = "example-ns"
        self.maps = []
        sources = []
        for n in range(9):
            name = f"{_BASE}-{n}" if n else _BASE
            labels = dict(_LABELS)
            if n:
                labels["kubeagents.x-k8s.io/minter-policy-shard"] = str(n)
            meta = dict(name=name, namespace=self.namespace, labels=labels, uid=f"map-{n}", resourceVersion=str(n + 1))
            self.maps.append(dict(apiVersion="v1", kind="ConfigMap", metadata=meta))
            sources.append({"configMap": {"name": name, **({"optional": True} if n else {})}})
        self.maps[0]["data"] = {"default.yaml": "base", "repo.yaml": "identical"}
        self.target = {"name": "config-volume", "projected": {"sources": sources}}
        container = dict(
            name="token-minter",
            image="ghcr.io/gke-labs/kube-agents/github-token-minter:0.64.0",
            volumeMounts=[dict(name="config-volume", mountPath="/etc/minty/org")],
        )
        pod = dict(serviceAccountName="kubeagents-github-minter", containers=[container], volumes=[self.target])
        self.desired = dict(
            apiVersion="apps/v1",
            kind="Deployment",
            metadata=dict(name=_NAME, namespace="example-ns", labels=dict(_LABELS, app=_NAME)),
            spec=dict(selector={"matchLabels": {"app": _NAME}}, template={"spec": pod}),
        )
        self.live = deepcopy(self.desired)
        self.live["metadata"].update(uid="original", resourceVersion="17", generation=2)
        self.live["spec"].update(
            replicas=2, strategy={"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 1, "maxSurge": 1}}
        )
        self.live["status"] = dict(
            observedGeneration=2, replicas=2, updatedReplicas=2, readyReplicas=2, availableReplicas=2
        )
        _pod(self.live)["containers"][0]["image"] = "ghcr.io/gke-labs/kube-agents/github-token-minter:0.62.0"
        _pod(self.live)["volumes"] = [{"name": "ghes-ca", "secret": {"secretName": "example-ca"}}, deepcopy(_LEGACY)]
        _pod(self.live)["containers"][0]["volumeMounts"].append(dict(name="ghes-ca", mountPath="/etc/ca"))
        self.patches = []
        self.refuse_dry_run = self.change_spec = self.change_maps = self.conflict = False
        self.change_owner = self.missing_shard = False

    def _kubectl(self, command, **kwargs):
        self.assertEqual(command[:5], ["kubectl", "--context", self.context, "--namespace", self.namespace])
        args = command[5:]
        if args[:3] == ["get", "deployment", _NAME]:
            obj = self.live
        elif args[:2] == ["get", "configmap"]:
            self.assertEqual(args[2:11], [cm["metadata"]["name"] for cm in self.maps])
            obj = {"items": self.maps[:-1] if self.missing_shard else self.maps}
        else:
            self.assertEqual(args[:4], ["patch", "deployment", _NAME, "--type=json"])
            dry = "--dry-run=server" in args
            ops = json.loads(args[args.index("--patch") + 1])
            self.patches.append((dry, ops))
            if self.change_maps:
                self.maps[1]["metadata"]["resourceVersion"] = "99"
            if self.refuse_dry_run or (not dry and self.conflict):
                return subprocess.CompletedProcess(command, 1, "", "conflict")
            obj = deepcopy(self.live)
            _pod(obj)["volumes"][1] = deepcopy(ops[-1]["value"])
            _pod(obj)["volumes"][1]["projected"]["defaultMode"] = 420
            if self.change_spec:
                obj["spec"]["replicas"] = 1
            if self.change_owner:
                obj["metadata"]["ownerReferences"] = [{"name": "other"}]
        return subprocess.CompletedProcess(command, 0, json.dumps(obj), "")

    def _run(self, *args, expected=0, manifest=None):
        from scripts.installer import upgrade_minter_volume

        output = io.StringIO()
        with (
            patch("subprocess.run", self._kubectl),
            patch("sys.stdin", io.TextIOWrapper(io.BytesIO((manifest or json.dumps(self.desired)).encode()))),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            code = upgrade_minter_volume.main(["--context", self.context, "--namespace", self.namespace, *args])
        self.assertEqual(code, expected, output.getvalue())
        return output.getvalue()

    def _preview_id(self):
        output = self._run()
        self.assertIn("--apply", output)
        match = re.search(r"^Preview ID: ([0-9a-f]{64})$", output, re.MULTILINE)
        self.assertIsNotNone(match, output)
        return match.group(1)

    def test_rejects_even_identical_shard_copies_without_verified_operator_reconciliation(self):
        self.maps[3]["data"] = {"repo.yaml": self.maps[0]["data"]["repo.yaml"]}
        output = self._run(expected=1)
        self.assertIn("empty", output)
        self.assertNotIn("Preview ID:", output)
        self.assertFalse(self.patches)

    def test_refuses_a_shard_populated_after_preview_without_disclosing_the_policy(self):
        approved = self._preview_id()
        self.patches.clear()
        self.maps[5]["data"] = {"repo.yaml": self.maps[0]["data"]["repo.yaml"]}
        output = self._run("--apply", approved, expected=1)
        self.assertIn("empty", output)
        self.assertNotIn("identical", output)
        self.assertFalse(self.patches)

    def test_no_preview_id_after_map_drift_during_dry_run(self):
        self.change_maps = True
        self.assertNotIn("Preview ID:", self._run(expected=1))
        self.assertEqual([dry for dry, _ in self.patches], [True])

    def test_stale_apply_is_refused_if_another_writer_already_migrated_the_deployment(self):
        approved = self._preview_id()
        self.patches.clear()
        _pod(self.live)["volumes"][1] = deepcopy(self.target)
        self.live["metadata"]["resourceVersion"] = "18"
        self.assertIn("preview", self._run("--apply", approved, expected=1))
        self.assertFalse(self.patches)

    def test_refuses_stale_preview_even_if_replacement_passes_the_same_checks(self):
        def change_namespace():
            self.namespace = "other-ns"
            for obj in [self.desired, self.live, *self.maps]:
                obj["metadata"]["namespace"] = self.namespace

        for reason, change in {
            "recreated deployment": lambda: self.live["metadata"].update(uid="replacement"),
            "deployment revision": lambda: self.live["metadata"].update(resourceVersion="18"),
            "recreated shard": lambda: self.maps[8]["metadata"].update(uid="replacement"),
            "base revision": lambda: self.maps[0]["metadata"].update(resourceVersion="999"),
            "render": lambda: self.desired["spec"].update(replicas=3),
            "namespace": change_namespace,
            "context": lambda: setattr(self, "context", "other"),
        }.items():
            with self.subTest(reason=reason):
                self.setUp()
                preview_id = self._preview_id()
                self.patches.clear()
                change()
                result = self._run("--apply", preview_id, expected=1)
                self.assertIn("preview", result)
                self.assertNotIn("Preview ID:", result)
                self.assertFalse(self.patches)
                self.assertNotEqual(self._preview_id(), preview_id)

    def test_preview_binds_the_whole_render_not_only_the_deployment(self):
        preview_id = self._preview_id()
        self.patches.clear()
        changed = json.dumps(self.desired) + "\n---\nkind: ConfigMap\nmetadata: {name: changed}\n"
        self._run("--apply", preview_id, manifest=changed, expected=1)
        self.assertFalse(self.patches)

    def test_default_only_previews_and_apply_replaces_the_volume_atomically(self):
        # Retaining the jointly owned configMap during SSA would give this volume two sources.
        self.assertEqual(set({**_LEGACY, **self.target}) - {"name"}, {"configMap", "projected"})
        expected = [
            {"op": "test", "path": "/metadata/uid", "value": "original"},
            {"op": "test", "path": "/metadata/resourceVersion", "value": "17"},
            {"op": "test", "path": _VOLUME_PATH, "value": _LEGACY},
            {"op": "replace", "path": _VOLUME_PATH, "value": self.target},
        ]
        preview_id = self._preview_id()
        self.assertEqual(self.patches, [(True, expected)])
        self.patches.clear()
        self._run("--apply", preview_id)
        self.assertEqual(self.patches, [(True, expected), (False, expected)])

    def test_requires_an_explicit_target_and_full_apply_flag(self):
        from scripts.installer import upgrade_minter_volume

        for argv in (
            ["--namespace", "example-ns"],
            ["--context", "test"],
            ["--namespace", "example-ns", "--context", "test", "--app"],
            ["--namespace", "example-ns", "--context", "test", "--apply"],
        ):
            with self.subTest(argv=argv), patch("subprocess.run") as run, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    upgrade_minter_volume.main(argv)
                run.assert_not_called()

    def test_image_repository_guard_preserves_registry_ports_for_digest_pins(self):
        for deploy, repo in ((self.desired, "minter"), (self.live, "foreign")):
            _pod(deploy)["containers"][0]["image"] = f"registry.example:5000/{repo}@sha256:{'a' * 64}"
        self._run(expected=1)
        self.assertFalse(self.patches)

    def test_already_projected_is_a_noop(self):
        _pod(self.live)["volumes"][1] = deepcopy(self.target)
        _pod(self.live)["volumes"][1]["projected"]["defaultMode"] = 420
        self.assertIn("already", self._run())
        self.assertFalse(self.patches)

    def test_refuses_wrong_target_unhealthy_deployment_or_unexpected_sources(self):
        for change in (
            lambda: self.desired["metadata"].update(namespace="elsewhere"),
            lambda: self.live["metadata"].update(name="different"),
            lambda: self.live["metadata"].update(deletionTimestamp="2026-01-01T00:00:00Z"),
            lambda: self.live["metadata"].update(ownerReferences=[{"name": "other"}]),
            lambda: self.live["metadata"]["labels"].update({"app.kubernetes.io/instance": "other"}),
            lambda: self.live["metadata"].update(annotations={"meta.helm.sh/release-name": "other"}),
            lambda: _pod(self.live).update(serviceAccountName="other"),
            lambda: _pod(self.live)["containers"][0]["volumeMounts"][0].update(mountPath="/etc/minty/other"),
            lambda: _pod(self.live)["containers"][0].update(image="unrelated:0.62.0"),
            lambda: self.live["status"].update(readyReplicas=1),
            lambda: self.live["spec"].update(paused=True),
            lambda: _pod(self.live)["volumes"].append(deepcopy(_LEGACY)),
            lambda: _pod(self.live)["volumes"][1]["configMap"].update(defaultMode=0o600),
            lambda: _pod(self.live)["volumes"][1]["configMap"].update(items=[]),
            lambda: _pod(self.live)["volumes"][1]["configMap"].update(name="other"),
            lambda: self.target["projected"]["sources"].append({"secret": {"name": "unrelated"}}),
            lambda: setattr(self, "missing_shard", True),
            lambda: self.maps[0]["data"].pop("default.yaml"),
            lambda: self.maps[1].update(binaryData={"repo.yaml": "YQ=="}),
            lambda: self.maps[2].update(data={"new.yaml": "new-policy"}),
            lambda: self.maps[3].update(data={"repo.yaml": "different-policy"}),
            lambda: self.maps[5]["metadata"].update(namespace="elsewhere"),
        ):
            with self.subTest(line=change.__code__.co_firstlineno):
                self.setUp()
                change()
                result = self._run(expected=1)
                self.assertNotIn("different-policy", result)
                self.assertFalse(self.patches)

    def test_no_write_after_server_refusal_mutating_admission_or_changed_maps(self):
        for fault in ("refuse_dry_run", "change_spec", "change_maps", "change_owner"):
            with self.subTest(fault=fault):
                self.setUp()
                preview_id = self._preview_id()
                self.patches.clear()
                setattr(self, fault, True)
                self._run("--apply", preview_id, expected=1)
                self.assertEqual([dry for dry, _ in self.patches], [True])

    def test_conflict_is_not_retried(self):
        preview_id = self._preview_id()
        self.patches.clear()
        self.conflict = True
        self._run("--apply", preview_id, expected=1)
        self.assertEqual([dry for dry, _ in self.patches], [True, False])

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_accepts_the_release_chart_render(self):
        rendered = subprocess.check_output(
            [
                "helm",
                "template",
                "example",
                str(_ROOT / "charts/kube-agents"),
                "--namespace",
                "example-ns",
                "--set",
                "githubMinter.enabled=true",
                "--set-string",
                "githubMinter.org=org,githubMinter.repo=repo",
                "--set-string",
                "platformAgent.harness.clusterName=test,platformAgent.harness.location=test,platformAgent.harness.projectId=test",
                "--show-only",
                "templates/github-minter.yaml",
            ],
            text=True,
        )
        self._run(manifest=rendered)
        self.assertEqual(self.patches[0][1][-1]["value"], self.target)
