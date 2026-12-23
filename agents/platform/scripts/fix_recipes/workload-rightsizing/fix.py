"""Thin declarative `edit-manifest` recipe for `workload-rightsizing`. Stdlib only."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentic.verify.declarative_recipe import (
    BINARY_BASE,
    _find_matching_doc,
    is_strict_int,
    make_edit_recipe,
    parse_cpu_millicores,
    parse_memory_bytes,
    quantity_ratio_allowed,
)
from fix_recipes import yaml_edit

KIND = "workload-rightsizing"
API_VERSION = "apps/v1"
OBJECT_KIND = "Deployment"

REQ_CPU_PATH = "spec.template.spec.containers.0.resources.requests.cpu"
REQ_MEM_PATH = "spec.template.spec.containers.0.resources.requests.memory"
LIM_CPU_PATH = "spec.template.spec.containers.0.resources.limits.cpu"
LIM_MEM_PATH = "spec.template.spec.containers.0.resources.limits.memory"

MIN_CPU_MILLICORES = 10.0
MAX_CPU_MILLICORES = 64_000.0
MIN_MEM_BYTES = float(16 * BINARY_BASE**2)
MAX_MEM_BYTES = float(512 * BINARY_BASE**3)
MIN_RESIZE_RATIO = 0.25
MAX_RESIZE_RATIO = 4.0


def _allow_cpu(_path: tuple[str | int, ...], old: object, new: object) -> bool:
    return quantity_ratio_allowed(
        parse_cpu_millicores(old),
        parse_cpu_millicores(new),
        min_value=MIN_CPU_MILLICORES,
        max_value=MAX_CPU_MILLICORES,
        min_ratio=MIN_RESIZE_RATIO,
        max_ratio=MAX_RESIZE_RATIO,
    )


def _allow_memory(_path: tuple[str | int, ...], old: object, new: object) -> bool:
    return quantity_ratio_allowed(
        parse_memory_bytes(old),
        parse_memory_bytes(new),
        min_value=MIN_MEM_BYTES,
        max_value=MAX_MEM_BYTES,
        min_ratio=MIN_RESIZE_RATIO,
        max_ratio=MAX_RESIZE_RATIO,
    )


_RECIPE = make_edit_recipe(
    kind=KIND,
    api_version=API_VERSION,
    object_kind=OBJECT_KIND,
    rules={
        REQ_CPU_PATH: _allow_cpu,
        REQ_MEM_PATH: _allow_memory,
        LIM_CPU_PATH: _allow_cpu,
        LIM_MEM_PATH: _allow_memory,
    },
)

def _read_optional_scalar(text: str, doc_index: int, dotted_path: str) -> Any:
    segments = [int(seg) if seg.isdigit() else seg for seg in dotted_path.split(".")]
    try:
        return yaml_edit.read_scalar(text, doc_index, segments)
    except yaml_edit.RefusedEdit:
        return None


def generate(candidate: Mapping[str, Any], finding_id: str) -> tuple[str, str] | None:
    """Apply bounded container-0 rightsizing edits after guarding target container identity."""
    if not isinstance(candidate, Mapping):
        return None
    manifest = candidate.get("manifest")
    if not isinstance(manifest, str):
        return None
    obj_ref = str(candidate.get("object") or "")
    obj_name = obj_ref.partition("/")[2] if "/" in obj_ref else obj_ref
    namespace = str(candidate.get("namespace") or "")
    doc_index = candidate.get("doc_index")
    if doc_index is None:
        doc_index = _find_matching_doc(manifest, API_VERSION, OBJECT_KIND, obj_name, namespace)
    if not is_strict_int(doc_index) or doc_index < 0:
        return None
    first_name = _read_optional_scalar(manifest, doc_index, "spec.template.spec.containers.0.name")
    target_container = str(candidate.get("container") or candidate.get("container_name") or "").strip()
    if target_container:
        if str(first_name or "") != target_container:
            return None
    else:
        second_name = _read_optional_scalar(manifest, doc_index, "spec.template.spec.containers.1.name")
        if second_name is not None:
            return None
    built = _RECIPE.generate(candidate, finding_id)
    if built is None:
        return None
    name, updated = built
    req_cpu = parse_cpu_millicores(_read_optional_scalar(updated, doc_index, REQ_CPU_PATH))
    lim_cpu = parse_cpu_millicores(_read_optional_scalar(updated, doc_index, LIM_CPU_PATH))
    if req_cpu is not None and lim_cpu is not None and req_cpu > lim_cpu:
        return None
    req_mem = parse_memory_bytes(_read_optional_scalar(updated, doc_index, REQ_MEM_PATH))
    lim_mem = parse_memory_bytes(_read_optional_scalar(updated, doc_index, LIM_MEM_PATH))
    if req_mem is not None and lim_mem is not None and req_mem > lim_mem:
        return None
    return name, updated


allowed_edit = _RECIPE.allowed_edit
read_inputs = _RECIPE.read_inputs
describe_change = _RECIPE.describe_change
