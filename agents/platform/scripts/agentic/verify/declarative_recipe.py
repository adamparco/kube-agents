"""Stdlib-only helper for thin declarative `edit-manifest` fix recipes.

Must remain strictly stdlib-only (plus `fix_recipes.yaml_edit`) because the
credential proxy imports `fix_recipes/<kind>/fix.py` and `checks.py` without
PyYAML or third-party packages.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from fix_recipes import yaml_edit

PASS = "pass"
FAIL = "fail"
UNKNOWN = "unknown"

MILLICORES_PER_CORE = 1000.0
NANOCORES_PER_MILLICORE = 1_000_000.0
MICROCORES_PER_MILLICORE = 1000.0

BINARY_BASE = 1024
DECIMAL_BASE = 1000
MEMORY_MULTIPLIERS: dict[str, float] = {
    "": 1.0,
    "Ki": float(BINARY_BASE),
    "Mi": float(BINARY_BASE**2),
    "Gi": float(BINARY_BASE**3),
    "Ti": float(BINARY_BASE**4),
    "Pi": float(BINARY_BASE**5),
    "Ei": float(BINARY_BASE**6),
    "k": float(DECIMAL_BASE),
    "K": float(DECIMAL_BASE),
    "M": float(DECIMAL_BASE**2),
    "G": float(DECIMAL_BASE**3),
    "T": float(DECIMAL_BASE**4),
    "P": float(DECIMAL_BASE**5),
    "E": float(DECIMAL_BASE**6),
}

MIN_PERCENT = 0
MAX_PERCENT = 100
CPU_QUANTITY_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([nmu]?)$")
MEMORY_QUANTITY_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|Pi|Ei|[kKMGTPE])?$")
PERCENT_RE = re.compile(r"^([0-9]+)%$")

PathTuple = tuple[str | int, ...]
ScalarValue = str | int | bool
EditPredicate = Callable[[PathTuple, Any, Any], bool]
LiveCheckFn = Callable[[Any, list[dict[str, Any]], dict[str, Any]], dict[str, Any]]

SYSTEM_NAMESPACES = frozenset({
    "kube-system",
    "kube-public",
    "kube-node-lease",
    "gmp-system",
    "gmp-public",
    "gke-gmp-system",
    "cnrm-system",
    "configconnector-operator-system",
    "krmapihosting-system",
    "istio-system",
    "asm-system",
    "anthos-identity-service",
    "gatekeeper-system",
    "composer-system",
    "resource-group-system",
})
SYSTEM_NAMESPACE_PREFIXES = ("gke-", "config-management-")
ADDON_MANAGER_LABEL = "addonmanager.kubernetes.io/mode"
OPT_OUT_KEY = "kubeagents.x-k8s.io/reliability-audit"
OPT_OUT_VALUE = "exempt"


def is_strict_int(value: Any) -> bool:
    """Return True for ints excluding bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def parse_percent(raw: Any) -> int | None:
    """Parse an integer percentage string such as `'50%'` into `0..100`."""
    if not isinstance(raw, str):
        return None
    match = PERCENT_RE.fullmatch(raw.strip())
    if match is None:
        return None
    value = int(match.group(1))
    return value if MIN_PERCENT <= value <= MAX_PERCENT else None


def parse_cpu_millicores(raw: Any) -> float | None:
    """Parse a Kubernetes CPU quantity into millicores, or None when invalid."""
    if is_strict_int(raw) or isinstance(raw, float):
        number = float(raw)
        return number * MILLICORES_PER_CORE if math.isfinite(number) and number >= 0 else None
    if not isinstance(raw, str):
        return None
    match = CPU_QUANTITY_RE.fullmatch(raw.strip())
    if match is None:
        return None
    amount = float(match.group(1))
    unit = match.group(2)
    if not math.isfinite(amount) or amount < 0:
        return None
    if unit == "n":
        result = amount / NANOCORES_PER_MILLICORE
    elif unit == "u":
        result = amount / MICROCORES_PER_MILLICORE
    elif unit == "m":
        result = amount
    else:
        result = amount * MILLICORES_PER_CORE
    return result if math.isfinite(result) else None


def parse_memory_bytes(raw: Any) -> float | None:
    """Parse a Kubernetes memory quantity into bytes, or None when invalid."""
    if is_strict_int(raw) or isinstance(raw, float):
        number = float(raw)
        return number if math.isfinite(number) and number >= 0 else None
    if not isinstance(raw, str):
        return None
    match = MEMORY_QUANTITY_RE.fullmatch(raw.strip())
    if match is None:
        return None
    amount = float(match.group(1))
    suffix = match.group(2) or ""
    if not math.isfinite(amount) or amount < 0:
        return None
    result = amount * MEMORY_MULTIPLIERS[suffix]
    return result if math.isfinite(result) else None


def quantity_ratio_allowed(
    old_val: float | None,
    new_val: float | None,
    *,
    min_value: float,
    max_value: float,
    min_ratio: float,
    max_ratio: float,
) -> bool:
    """Check that a parsed quantity moved within `[min_value, max_value]` and ratio bounds."""
    if old_val is None or new_val is None or old_val <= 0 or new_val <= 0:
        return False
    if new_val == old_val:
        return False
    if not (min_value <= new_val <= max_value):
        return False
    ratio = new_val / old_val
    return min_ratio <= ratio <= max_ratio


def check_result(name: str, passed: bool, detail: str, status: str | None = None) -> dict[str, Any]:
    """Build one recipe safety-check result dict."""
    resolved = status or (PASS if passed else FAIL)
    return {
        "name": name,
        "passed": passed and resolved == PASS,
        "detail": detail,
        "status": resolved,
    }


def in_audit_scope(item: Mapping[str, Any], *, check_replicas: bool = True) -> bool:
    """Return True when a live Kubernetes object sits inside audit scope."""
    meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
    namespace = str(meta.get("namespace") or "")
    if namespace in SYSTEM_NAMESPACES or namespace.startswith(SYSTEM_NAMESPACE_PREFIXES):
        return False
    labels = meta.get("labels") if isinstance(meta.get("labels"), Mapping) else {}
    annotations = meta.get("annotations") if isinstance(meta.get("annotations"), Mapping) else {}
    if ADDON_MANAGER_LABEL in labels:
        return False
    if labels.get(OPT_OUT_KEY) == OPT_OUT_VALUE or annotations.get(OPT_OUT_KEY) == OPT_OUT_VALUE:
        return False
    if check_replicas:
        spec = item.get("spec") if isinstance(item.get("spec"), Mapping) else {}
        if spec.get("replicas") == 0:
            return False
    return True


def find_named_item(items: Sequence[Mapping[str, Any]], kind: str, name: str) -> dict[str, Any] | None:
    """Return the first mapping in `items` matching `kind` and `metadata.name`."""
    for item in items:
        if not isinstance(item, Mapping):
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
        if item.get("kind") == kind and str(meta.get("name") or "") == name:
            return dict(item)
    return None


def rollout_settled(item: Mapping[str, Any]) -> tuple[bool, str]:
    """Check whether a Deployment/StatefulSet observed its current generation and ready replicas."""
    meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
    spec = item.get("spec") if isinstance(item.get("spec"), Mapping) else {}
    status = item.get("status") if isinstance(item.get("status"), Mapping) else {}
    generation = meta.get("generation")
    observed = status.get("observedGeneration")
    if is_strict_int(generation) and (not is_strict_int(observed) or observed < generation):
        return False, f"status generation {observed} is behind spec generation {generation}"
    wanted = spec.get("replicas", 1)
    if wanted is None:
        wanted = 1
    ready = int(status.get("readyReplicas") or 0)
    if is_strict_int(wanted) and ready < wanted:
        return False, f"only {ready} of {wanted} replicas are ready"
    return True, f"rollout settled ({ready}/{wanted} ready)"


def normalize_path(raw: str | Sequence[str | int]) -> PathTuple:
    """Convert a dotted path or segment sequence into a `yaml_edit` path tuple."""
    if isinstance(raw, str):
        return tuple(int(seg) if seg.isdigit() else seg for seg in raw.split("."))
    return tuple(raw)


def _find_matching_doc(text: str, api_version: str, object_kind: str, name: str, namespace: str) -> int | None:
    """Locate the single document in `text` matching identity fields, or None."""
    spans = yaml_edit.document_spans(text)
    matches: list[int] = []
    for idx in range(len(spans)):
        try:
            doc_api = yaml_edit.read_scalar(text, idx, ["apiVersion"])
            doc_kind = yaml_edit.read_scalar(text, idx, ["kind"])
            doc_name = yaml_edit.read_scalar(text, idx, ["metadata", "name"])
        except yaml_edit.RefusedEdit:
            continue
        if (doc_api, doc_kind) != (api_version, object_kind):
            continue
        if name and str(doc_name) != name:
            continue
        if namespace:
            try:
                doc_ns = str(yaml_edit.read_scalar(text, idx, ["metadata", "namespace"]))
            except yaml_edit.RefusedEdit:
                doc_ns = ""
            if doc_ns and doc_ns != namespace:
                continue
        matches.append(idx)
    return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class DeclarativeEditRecipe:
    """Declarative binding for an `edit-manifest` fix recipe's `fix.py`."""

    kind: str
    api_version: str
    object_kind: str
    rules: Mapping[PathTuple, EditPredicate]

    def allowed_edit(self, path: Sequence[str | int], old: Any, new: Any) -> bool:
        """Return True iff `path` is declared and its predicate accepts `(old, new)`."""
        key = normalize_path(path)
        predicate = self.rules.get(key)
        if predicate is None:
            return False
        if type(old) is not type(new):
            return False
        return predicate(key, old, new) is True

    def generate(self, candidate: Mapping[str, Any], finding_id: str) -> tuple[str, str] | None:
        """Apply declared scalar edits to `candidate['manifest']`, or return None.

        Expected keys on `candidate`: `manifest` (str), `edits` (mapping of
        dotted path or tuple -> new scalar value), and optional `object`
        (`Kind/name`), `namespace`, `doc_index`.
        """
        del finding_id  # Preserved for the uniform recipe `fix.py` signature.
        if not isinstance(candidate, Mapping):
            return None
        manifest = candidate.get("manifest")
        raw_edits = candidate.get("edits")
        if not isinstance(manifest, str) or not isinstance(raw_edits, Mapping) or not raw_edits:
            return None
        obj_ref = str(candidate.get("object") or "")
        obj_name = obj_ref.partition("/")[2] if "/" in obj_ref else obj_ref
        namespace = str(candidate.get("namespace") or "")
        doc_index = candidate.get("doc_index")
        try:
            if doc_index is None:
                doc_index = _find_matching_doc(manifest, self.api_version, self.object_kind, obj_name, namespace)
            else:
                if not is_strict_int(doc_index) or doc_index < 0:
                    return None
                doc_api = yaml_edit.read_scalar(manifest, doc_index, ["apiVersion"])
                doc_kind = yaml_edit.read_scalar(manifest, doc_index, ["kind"])
                if (doc_api, doc_kind) != (self.api_version, self.object_kind):
                    return None
            if not is_strict_int(doc_index):
                return None
            updated = manifest
            for raw_path, new_val in raw_edits.items():
                path = normalize_path(raw_path)
                if path not in self.rules:
                    return None
                old_val = yaml_edit.read_scalar(updated, doc_index, list(path))
                if not self.allowed_edit(path, old_val, new_val):
                    return None
                updated = yaml_edit.set_scalar(updated, doc_index, list(path), new_val)
            name = str(yaml_edit.read_scalar(manifest, doc_index, ["metadata", "name"]))
        except yaml_edit.RefusedEdit:
            return None
        return (name, updated) if updated != manifest else None

    def read_inputs(self, text: str) -> tuple[dict[str, Any], str] | None:
        """Always return None: `edit-manifest` recipes are verified by `automerge_edit`, not `verify_added_manifest`."""
        del text
        return None

    def describe_change(self, finding: Mapping[str, Any], file_text: str | None) -> tuple[SimpleNamespace | None, str]:
        """Extract `(change, "")` for `fix_preflight` from a single flat manifest."""
        if not isinstance(file_text, str) or not file_text:
            return None, f"the {self.kind} fix has no readable manifest text"
        obj_ref = str(finding.get("object") or "")
        obj_name = obj_ref.partition("/")[2] if "/" in obj_ref else obj_ref
        namespace = str(finding.get("namespace") or "")
        try:
            doc_index = _find_matching_doc(file_text, self.api_version, self.object_kind, obj_name, namespace)
            if doc_index is None:
                return None, f"manifest does not match a single {self.api_version} {self.object_kind} for {obj_ref or 'target'}"
            name = str(yaml_edit.read_scalar(file_text, doc_index, ["metadata", "name"]))
            values: dict[str, Any] = {}
            for path in self.rules:
                try:
                    values[".".join(map(str, path))] = yaml_edit.read_scalar(file_text, doc_index, list(path))
                except yaml_edit.RefusedEdit as exc:
                    if exc.reason != "path-missing":
                        raise
        except yaml_edit.RefusedEdit as exc:
            return None, f"manifest rejected by strict YAML reader ({exc.reason})"
        change = SimpleNamespace(
            object=obj_ref or f"{self.object_kind}/{name}",
            namespace=namespace,
            name=name,
            object_kind=self.object_kind,
            values=values,
        )
        return change, ""


def make_edit_recipe(
    *,
    kind: str,
    api_version: str,
    object_kind: str,
    rules: Mapping[str | PathTuple, EditPredicate],
) -> DeclarativeEditRecipe:
    """Build a `DeclarativeEditRecipe` accepting dotted string or tuple keys."""
    normalized = {normalize_path(path): pred for path, pred in rules.items()}
    return DeclarativeEditRecipe(kind=kind, api_version=api_version, object_kind=object_kind, rules=normalized)


def make_live_checks(
    check_names: Sequence[str],
    evaluator: Callable[[Any, list[dict[str, Any]]], list[dict[str, Any]]],
) -> tuple[Callable[[str], list[dict[str, Any]]], Callable[[Any, Mapping[str, Any]], list[dict[str, Any]]]]:
    """Return `(unanswered, checks)` callables matching the `fix_recipes` checks interface."""
    names = tuple(check_names)

    def unanswered(detail: str) -> list[dict[str, Any]]:
        return [check_result(name, False, detail, UNKNOWN) for name in names]

    def checks(change: Any, live: Mapping[str, Any]) -> list[dict[str, Any]]:
        namespace = str(getattr(change, "namespace", "") or "")
        raw_items = live.get("items") if isinstance(live, Mapping) else None
        if not isinstance(raw_items, list):
            return unanswered("namespace read returned no items list")
        scoped = [
            dict(item)
            for item in raw_items
            if isinstance(item, Mapping)
            and (not namespace or str((item.get("metadata") or {}).get("namespace") or "") == namespace)
        ]
        return evaluator(change, scoped)

    return unanswered, checks
