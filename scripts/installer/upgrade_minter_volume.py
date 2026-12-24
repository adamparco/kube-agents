#!/usr/bin/env python3
"""Preview the GitHub minter's one-time volume migration from a pinned Helm render on stdin."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

import yaml


MINTER = "github-token-minter"
CONTAINER = "token-minter"
VOLUME = "config-volume"
MOUNT_PREFIX = "/etc/minty/"
VOLUMES_PATH = "/spec/template/spec/volumes"
BASE = f"{MINTER}-config"
# The only projection supported by the chart and the operator since 0.64.0.
SHARD_COUNT = 8
MAPS = [BASE] + [f"{BASE}-{n}" for n in range(1, SHARD_COUNT + 1)]
LEGACY = {"name": VOLUME, "configMap": {"name": BASE}}
PROJECTED = {
    "name": VOLUME,
    "projected": {
        "sources": [{"configMap": {"name": name, **({"optional": True} if n else {})}} for n, name in enumerate(MAPS)]
    },
}
DEFAULT_MODE = 0o644
INSTANCE = "app.kubernetes.io/instance"
PART_OF = "app.kubernetes.io/part-of"
SHARD_LABEL = "kubeagents.x-k8s.io/minter-policy-shard"
TRACKED = "kubeagents.x-k8s.io/managed-minter-keys"
POLICY_SUFFIX = ".yaml"
SHARD_HASH_BYTES = 4
OPERATOR_REPOSITORY = "ghcr.io/gke-labs/kube-agents/k8s-operator"
OPERATOR_SUFFIX = "-controller-manager"
MANAGER_PATH = "/manager"
OPERATOR_LABEL = "app.kubernetes.io/name"
VERSION_LABEL = "app.kubernetes.io/version"
CHART_LABEL = "helm.sh/chart"
GA_RELEASES = Path(__file__).resolve().parents[1] / "release/release-dates.txt"
GA_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
FIRST_SHARD_RELEASE = (0, 64, 0)
HELM_RELEASE = "meta.helm.sh/release-name"
HELM_NAMESPACE = "meta.helm.sh/release-namespace"
STABLE_METADATA = (
    "uid",
    "name",
    "namespace",
    "labels",
    "annotations",
    "ownerReferences",
    "finalizers",
    "deletionTimestamp",
)
READY_COUNTS = ("replicas", "readyReplicas", "availableReplicas", "updatedReplicas")
REQUEST_TIMEOUT = "--request-timeout=30s"


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def check_object(obj, name, namespace, release):
    meta = obj["metadata"]
    labels = meta["labels"]
    annotations = meta.get("annotations", {})
    require(
        meta["name"] == name
        and meta["namespace"] == namespace
        and not meta.get("deletionTimestamp")
        and not meta.get("ownerReferences")
        and labels[PART_OF] == "kube-agents"
        and labels[INSTANCE] == release
        and release
        and annotations.get(HELM_RELEASE, release) == release
        and annotations.get(HELM_NAMESPACE, namespace) == namespace,
        f"{name}: unexpected identity, namespace, release or owner, or deletion in progress",
    )


def minter(deploy, namespace, release):
    check_object(deploy, MINTER, namespace, release)
    spec = deploy["spec"]
    require(
        deploy["apiVersion"] == "apps/v1"
        and deploy["kind"] == "Deployment"
        and deploy["metadata"]["labels"]["app"] == MINTER
        and spec["selector"] == {"matchLabels": {"app": MINTER}},
        "unexpected minter Deployment",
    )
    pod = spec["template"]["spec"]
    (container,) = [c for c in pod["containers"] if c["name"] == CONTAINER]
    (mount,) = [m for m in container["volumeMounts"] if m["name"] == VOLUME]
    path = mount["mountPath"]
    require(
        path.startswith(MOUNT_PREFIX) and path[len(MOUNT_PREFIX) :] and mount == {"name": VOLUME, "mountPath": path},
        "unexpected minter policy mount",
    )
    # A port belongs to the registry. Only a colon in the final component starts a tag.
    prefix, slash, image = container["image"].partition("@")[0].rpartition("/")
    repository = prefix + slash + image.partition(":")[0]
    (index,) = [i for i, volume in enumerate(pod["volumes"]) if volume["name"] == VOLUME]
    return (path, pod["serviceAccountName"], repository), index, pod["volumes"][index]


def matches(volume, expected, source):
    # The API defaults the file mode, the chart omits it. No other customisation is safe to drop.
    return volume == expected or volume == {**expected, source: {**expected[source], "defaultMode": DEFAULT_MODE}}


def operator_evidence(kubectl, namespace, release, desired, operator):
    # Trust only the official repository and a published GA known to this helper. Chart version
    # alone is insufficient: operator.image.tag can keep an old manager on a newer chart.
    version = desired["metadata"]["labels"][VERSION_LABEL]
    require(
        GA_VERSION.fullmatch(version)
        and tuple(map(int, version.split("."))) >= FIRST_SHARD_RELEASE
        and any(line.startswith(version + " ") for line in GA_RELEASES.read_text().splitlines()),
        "expected a published shard-aware GA in the helper's release list",
    )
    name = release + OPERATOR_SUFFIX
    image = f"{OPERATOR_REPOSITORY}:{version}"
    selector = {OPERATOR_LABEL: "kube-agents-operator", INSTANCE: release}
    live = kubectl("get", "deployment", name)
    for obj in (desired, operator, live):
        labels = obj["metadata"]["labels"]
        require(
            labels[VERSION_LABEL] == version
            and labels[CHART_LABEL] == f"kube-agents-{version}"
            and labels["app.kubernetes.io/managed-by"] == "Helm",
            "operator release labels do not match the render",
        )
    (expected,) = operator["spec"]["template"]["spec"]["containers"]
    for obj in (operator, live):
        check_object(obj, name, namespace, release)
        spec = obj["spec"]
        pod = spec["template"]["spec"]
        (manager,) = pod["containers"]
        require(
            obj["apiVersion"] == "apps/v1"
            and obj["kind"] == "Deployment"
            and obj["metadata"]["labels"][OPERATOR_LABEL] == selector[OPERATOR_LABEL]
            and spec["selector"] == {"matchLabels": selector}
            and selector.items() <= spec["template"]["metadata"]["labels"].items()
            and not spec.get("paused")
            and spec["strategy"]["type"] == "RollingUpdate"
            and pod["serviceAccountName"] == f"{release}-operator-sa"
            and manager["name"] == "manager"
            and manager["command"] == [MANAGER_PATH]
            and manager["args"] == expected["args"]
            and "--leader-elect" in manager["args"]
            and manager.get("volumeMounts", []) == expected.get("volumeMounts", [])
            and all(m["mountPath"] not in ("/", MANAGER_PATH) for m in manager.get("volumeMounts", []))
            and manager["image"] == image,
            f"expected the chart's controller manager running {image}",
        )
    meta, spec, status = live["metadata"], live["spec"], live["status"]
    require(
        meta["uid"]
        and meta["resourceVersion"]
        and status["observedGeneration"] == meta["generation"]
        and not status.get("terminatingReplicas")
        and not status.get("unavailableReplicas")
        and spec["replicas"] == operator["spec"]["replicas"] > 0
        and all(status.get(k) == spec["replicas"] for k in READY_COUNTS),
        "operator rollout is not healthy and settled",
    )
    return (meta["uid"], meta["resourceVersion"], image)


def check_tracked_copies(maps):
    # Mirror minterPolicyShardOf and serializeManagedKeysAnnotation in the operator. Only
    # operator-tracked copies are pruned on revocation. Reject shard-only policies and drift.
    base = maps[BASE]["data"]
    copies = set()
    for n, name in enumerate(MAPS[1:], 1):
        data = maps[name].get("data", {})
        tracked = maps[name]["metadata"].get("annotations", {}).get(TRACKED, "")
        require(tracked == ",".join(sorted(data)), f"{name} contains untracked or missing policies")
        for key, value in data.items():
            require(
                key != "default.yaml" and key.endswith(POLICY_SUFFIX) and value and base.get(key) == value,
                f"{name} contains a new or changed policy",
            )
            repo = key[: -len(POLICY_SUFFIX)].lower()
            prefix = hashlib.sha256(repo.encode()).digest()[:SHARD_HASH_BYTES]
            require(repo and 1 + int.from_bytes(prefix, "big") % SHARD_COUNT == n, f"wrong policy shard: {name}")
            copies.add(key)
    tracked = maps[BASE]["metadata"].get("annotations", {}).get(TRACKED, "")
    require(copies and tracked == ",".join(sorted(copies)), "base and hashed policy ownership differ")


def policy_versions(kubectl, namespace, release, desired, operator):
    items = kubectl("get", "configmap", *MAPS)["items"]
    maps = {item["metadata"]["name"]: item for item in items}
    require(len(items) == len(MAPS) and maps.keys() == set(MAPS), "expected all nine minter ConfigMaps")
    require(maps[BASE].get("data", {}).get("default.yaml"), "missing base policy")
    versions = {}
    for n, name in enumerate(MAPS):
        item = maps[name]
        check_object(item, name, namespace, release)
        require(
            item["kind"] == "ConfigMap" and not item.get("binaryData") and not item.get("immutable"),
            f"unexpected data or immutable policy map: {name}",
        )
        meta = item["metadata"]
        require(meta.get("uid") and meta.get("resourceVersion"), f"missing UID or resourceVersion on {name}")
        versions[name] = (meta["uid"], meta["resourceVersion"])
        if n:
            require(meta["labels"][SHARD_LABEL] == str(n), f"unexpected shard label on {name}")
    if any(maps[name].get("data") for name in MAPS[1:]):
        require(operator is not None, "hashed shards must be empty unless the matching operator render is supplied")
        check_tracked_copies(maps)
    if operator is not None:
        versions[release + OPERATOR_SUFFIX] = operator_evidence(kubectl, namespace, release, desired, operator)
    return versions


def migrate(args, desired, operator, render_digest):
    def kubectl(*words):
        command = [
            "kubectl",
            "--context",
            args.context,
            "--namespace",
            args.namespace,
            *words,
            REQUEST_TIMEOUT,
            "-o",
            "json",
        ]
        result = subprocess.run(command, capture_output=True, text=True)
        # Never echo a policy, a rendered manifest or an admission error containing one.
        require(result.returncode == 0, f"kubectl {words[0]} {words[1]} failed; check live state before retrying")
        return json.loads(result.stdout)

    release = desired["metadata"]["labels"][INSTANCE]
    target, _, volume = minter(desired, args.namespace, release)
    require(volume == PROJECTED, "expected the released nine-source config-volume projection")
    live = kubectl("get", "deployment", MINTER)
    actual, index, old = minter(live, args.namespace, release)
    require(actual == target, "minter mount, ServiceAccount or image repository does not match the render")
    if matches(old, PROJECTED, "projected"):
        require(args.apply is None, "The minter has already migrated; this preview is stale. No patch made.")
        print(f"{MINTER} already projects the policy shards; no patch needed.")
        return
    require(matches(old, LEGACY, "configMap"), "expected the unmodified legacy config-volume source")
    meta, spec, status = live["metadata"], live["spec"], live["status"]
    require(
        meta["uid"]
        and meta["resourceVersion"]
        and not spec.get("paused")
        and spec["strategy"]["type"] == "RollingUpdate"
        and spec["strategy"]["rollingUpdate"]["maxUnavailable"] == 1
        and status["observedGeneration"] == meta["generation"]
        and spec["replicas"] > 1
        and all(status.get(key) == spec["replicas"] for key in READY_COUNTS),
        "expected a healthy, settled RollingUpdate minter with at least two replicas",
    )
    versions = policy_versions(kubectl, args.namespace, release, desired, operator)
    path = f"{VOLUMES_PATH}/{index}"
    patch = [
        {"op": "test", "path": "/metadata/uid", "value": meta["uid"]},
        {"op": "test", "path": "/metadata/resourceVersion", "value": meta["resourceVersion"]},
        {"op": "test", "path": path, "value": old},
        {"op": "replace", "path": path, "value": PROJECTED},
    ]

    # Bind the approval to the whole input and the exact patch, including its UID and version tests.
    preview = [args.context, args.namespace, render_digest, patch, versions]
    preview_id = hashlib.sha256(json.dumps(preview, sort_keys=True).encode()).hexdigest()
    if args.apply is not None:
        require(args.apply == preview_id, "The preview ID does not match. Preview again and obtain fresh approval.")

    def submit(*flags):
        result = kubectl("patch", "deployment", MINTER, "--type=json", "--patch", json.dumps(patch), *flags)
        volumes = result["spec"]["template"]["spec"]["volumes"]
        require(matches(volumes[index], PROJECTED, "projected"), "unexpected projection in patch result")
        volumes[index] = old
        require(
            result["spec"] == spec and all(result["metadata"].get(k) == meta.get(k) for k in STABLE_METADATA),
            "patch result changed more than the minter volume; inspect the Deployment",
        )

    print(f"{args.context}/{args.namespace}: {MINTER} {VOLUME} from {BASE} to nine projected ConfigMaps")
    if operator is not None:
        print(f"Verified settled operator: {versions[release + OPERATOR_SUFFIX][-1]}")
    submit("--dry-run=server")
    require(
        versions == policy_versions(kubectl, args.namespace, release, desired, operator),
        "policy ConfigMaps or operator changed during preview",
    )
    if args.apply is None:
        print("Server dry run passed. No changes made. After approval, re-run with --apply PREVIEW_ID.")
        print(f"Preview ID: {preview_id}")
        return
    submit()
    print(f"Updated {VOLUME}. Verify the {MINTER} and shard-aware operator rollouts before resuming policy writes.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--context", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument(
        "--apply", metavar="PREVIEW_ID", help="apply only the approved preview after repeating the server dry run"
    )
    args = parser.parse_args(argv)
    if not args.context.strip() or not args.namespace.strip():
        parser.error("an explicit context and namespace are required")
    try:
        render = sys.stdin.buffer.read()
        deployments = [doc for doc in yaml.safe_load_all(render) if doc and doc.get("kind") == "Deployment"]
        (desired,) = [doc for doc in deployments if doc["metadata"]["name"] == MINTER]
        deployments.remove(desired)
        operator = deployments.pop() if deployments else None
        require(not deployments, "expected only the minter and optional operator Deployments")
        migrate(args, desired, operator, hashlib.sha256(render).hexdigest())
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, yaml.YAMLError):
        print(
            "Check kubectl, live resources and chart render: expected the minter and optional operator Deployments.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
