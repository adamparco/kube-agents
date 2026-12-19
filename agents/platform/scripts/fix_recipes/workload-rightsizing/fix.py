"""Thin declarative `edit-manifest` recipe for `workload-rightsizing`. Stdlib only."""

from __future__ import annotations

from agentic.verify.declarative_recipe import (
    BINARY_BASE,
    make_edit_recipe,
    parse_cpu_millicores,
    parse_memory_bytes,
    quantity_ratio_allowed,
)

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

allowed_edit = _RECIPE.allowed_edit
generate = _RECIPE.generate
read_inputs = _RECIPE.read_inputs
describe_change = _RECIPE.describe_change
