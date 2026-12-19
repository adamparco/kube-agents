"""Thin declarative `edit-manifest` recipe for `fsgroup-on-root-mismatch`. Stdlib only."""

from __future__ import annotations

from agentic.verify.declarative_recipe import is_strict_int, make_edit_recipe

KIND = "fsgroup-on-root-mismatch"
API_VERSION = "apps/v1"
OBJECT_KIND = "Deployment"
POLICY_PATH = "spec.template.spec.securityContext.fsGroupChangePolicy"
GID_PATH = "spec.template.spec.securityContext.fsGroup"
POLICY_ALWAYS = "Always"
POLICY_ON_ROOT_MISMATCH = "OnRootMismatch"
MIN_NONROOT_GID = 1
MAX_NONROOT_GID = 65534


def _allow_policy(_path: tuple[str | int, ...], old: object, new: object) -> bool:
    return old == POLICY_ALWAYS and new == POLICY_ON_ROOT_MISMATCH


def _allow_gid(_path: tuple[str | int, ...], old: object, new: object) -> bool:
    return is_strict_int(old) and is_strict_int(new) and old == 0 and MIN_NONROOT_GID <= new <= MAX_NONROOT_GID


_RECIPE = make_edit_recipe(
    kind=KIND,
    api_version=API_VERSION,
    object_kind=OBJECT_KIND,
    rules={POLICY_PATH: _allow_policy, GID_PATH: _allow_gid},
)

allowed_edit = _RECIPE.allowed_edit
generate = _RECIPE.generate
read_inputs = _RECIPE.read_inputs
describe_change = _RECIPE.describe_change
