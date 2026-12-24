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
_TRACKED = "kubeagents.x-k8s.io/managed-minter-keys"
_OPERATOR = "example-controller-manager"
_OPERATOR_REPO = "ghcr.io/gke-labs/kube-agents/k8s-operator"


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
        self.operator_render = None
        self.change_operator = False

    def _partial_upgrade(self, version="0.64.0"):
        # The operator copies repo.yaml to its hashed shard even before the minter switches mounts.
        self.maps[3]["data"] = {"repo.yaml": self.maps[0]["data"]["repo.yaml"]}
        for n in (0, 3):
            self.maps[n]["metadata"]["annotations"] = {_TRACKED: "repo.yaml"}
        labels = {
            "app.kubernetes.io/version": version,
            "helm.sh/chart": f"kube-agents-{version}",
            "app.kubernetes.io/managed-by": "Helm",
        }
        self.desired["metadata"]["labels"].update(labels)
        selector = {"app.kubernetes.io/name": "kube-agents-operator", "app.kubernetes.io/instance": "example"}
        manager = dict(
            name="manager", command=["/manager"], args=["--leader-elect"], image=f"{_OPERATOR_REPO}:{version}"
        )
        pod = dict(serviceAccountName="example-operator-sa", containers=[manager])
        self.operator_render = dict(
            apiVersion="apps/v1",
            kind="Deployment",
            metadata=dict(name=_OPERATOR, namespace=self.namespace, labels={**_LABELS, **labels, **selector}),
            spec=dict(
                replicas=1,
                strategy={"type": "RollingUpdate"},
                selector={"matchLabels": selector},
                template={"metadata": {"labels": selector}, "spec": pod},
            ),
        )
        self.operator = deepcopy(self.operator_render)
        self.operator["metadata"].update(uid="controller", resourceVersion="23", generation=5)
        self.operator["status"] = dict(
            observedGeneration=5, replicas=1, updatedReplicas=1, readyReplicas=1, availableReplicas=1
        )

    def _kubectl(self, command, **kwargs):
        self.assertEqual(command[:5], ["kubectl", "--context", self.context, "--namespace", self.namespace])
        args = command[5:]
        if args[:3] == ["get", "deployment", _NAME]:
            obj = self.live
        elif args[:3] == ["get", "deployment", _OPERATOR]:
            obj = self.operator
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
            if self.change_operator:
                self.operator["metadata"]["resourceVersion"] = "24"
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
        if manifest is None:
            manifest = json.dumps(self.desired)
            if self.operator_render is not None:
                manifest += "\n---\n" + json.dumps(self.operator_render)
        with (
            patch("subprocess.run", self._kubectl),
            patch("sys.stdin", io.TextIOWrapper(io.BytesIO(manifest.encode()))),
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

    def test_recovers_only_tracked_copies_with_a_settled_matching_official_operator(self):
        self._partial_upgrade()
        approved = self._preview_id()
        self.patches.clear()
        self._run("--apply", approved)
        self.assertEqual([dry for dry, _ in self.patches], [True, False])
        self.assertEqual(self.patches[-1][1][-1], {"op": "replace", "path": _VOLUME_PATH, "value": self.target})

    def test_refuses_unverified_or_unhealthy_operator_and_unowned_copies(self):
        def set_image(image):
            for d in (self.operator, self.operator_render):
                _pod(d)["containers"][0]["image"] = image

        def move_copy_to_wrong_shard():
            self.maps[4]["data"] = self.maps[3].pop("data")
            self.maps[4]["metadata"]["annotations"] = self.maps[3]["metadata"].pop("annotations")

        for reason, change in {
            "old release": lambda: self._partial_upgrade("0.63.0"),
            "unknown GA": lambda: self._partial_upgrade("999.0.0"),
            "candidate": lambda: self._partial_upgrade("0.65.0-qa.a1234"),
            "third-party tag": lambda: set_image("example.org/k8s-operator:0.64.0"),
            "unverified digest": lambda: set_image(f"{_OPERATOR_REPO}:0.64.0@sha256:{'a' * 64}"),
            "old pin": lambda: set_image(f"{_OPERATOR_REPO}:0.63.0"),
            "old desired": lambda: _pod(self.operator_render)["containers"][0].update(image=f"{_OPERATOR_REPO}:0.63.0"),
            "live drift": lambda: _pod(self.operator)["containers"][0].update(image=f"{_OPERATOR_REPO}:0.65.0"),
            "wrong command": lambda: _pod(self.operator)["containers"][0].update(command=["/other"]),
            "changed arguments": lambda: _pod(self.operator)["containers"][0]["args"].append("--leader-elect=false"),
            "shadowed manager": lambda: _pod(self.operator)["containers"][0].update(
                volumeMounts=[{"mountPath": "/manager"}]
            ),
            "selector mismatch": lambda: self.operator["spec"]["selector"].update(matchLabels={"app": "other"}),
            "wrong identity": lambda: _pod(self.operator).update(serviceAccountName="other"),
            "wrong release": lambda: self.operator["metadata"]["labels"].update(
                {"app.kubernetes.io/instance": "other"}
            ),
            "other owner": lambda: self.operator["metadata"].update(ownerReferences=[{"name": "other"}]),
            "paused": lambda: self.operator["spec"].update(paused=True),
            "old generation": lambda: self.operator["status"].update(observedGeneration=4),
            "old replicas": lambda: self.operator["status"].update(updatedReplicas=0),
            "terminating replicas": lambda: self.operator["status"].update(terminatingReplicas=1),
            "zero scale": lambda: self.operator["spec"].update(replicas=0),
            "unhealthy": lambda: self.operator["status"].update(readyReplicas=0),
            "binary data": lambda: self.maps[3].update(binaryData={"extra.yaml": "YQ=="}),
            "missing base ownership": lambda: self.maps[0]["metadata"].pop("annotations"),
            "missing shard ownership": lambda: self.maps[3]["metadata"].pop("annotations"),
            "identity without policy": lambda: self.maps[3]["metadata"]["annotations"].update({_TRACKED: "other.yaml"}),
            "untracked extra key": lambda: self.maps[3]["data"].update({"default.yaml": "base"}),
            "different policy": lambda: self.maps[3]["data"].update({"repo.yaml": "different"}),
            "wrong shard": move_copy_to_wrong_shard,
            "immutable": lambda: self.maps[3].update(immutable=True),
        }.items():
            with self.subTest(reason=reason):
                self.setUp()
                self._partial_upgrade()
                change()
                self.assertNotIn("Preview ID:", self._run(expected=1))
                self.assertFalse(self.patches)

    def test_operator_identity_and_revision_are_bound_and_rechecked(self):
        for field in ("uid", "resourceVersion", "during-dry-run"):
            with self.subTest(field=field):
                self.setUp()
                self._partial_upgrade()
                approved = self._preview_id()
                self.patches.clear()
                if field == "during-dry-run":
                    self.change_operator = True
                else:
                    self.operator["metadata"][field] = "changed"
                self._run("--apply", approved, expected=1)
                self.assertEqual([dry for dry, _ in self.patches], [True] if self.change_operator else [])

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
