"""Thin declarative `edit-manifest` recipe for `hpa-floors-at-one`. Stdlib only."""

from __future__ import annotations

from agentic.verify.declarative_recipe import is_strict_int, make_edit_recipe

KIND = "hpa-floors-at-one"
API_VERSION = "autoscaling/v2"
OBJECT_KIND = "HorizontalPodAutoscaler"
FIELD_PATH = "spec.minReplicas"
OLD_FLOOR = 1
MIN_NEW_FLOOR = 2
MAX_NEW_FLOOR = 3


def _allow_raise_floor(_path: tuple[str | int, ...], old: object, new: object) -> bool:
    return is_strict_int(old) and is_strict_int(new) and old == OLD_FLOOR and MIN_NEW_FLOOR <= new <= MAX_NEW_FLOOR


_RECIPE = make_edit_recipe(
    kind=KIND,
    api_version=API_VERSION,
    object_kind=OBJECT_KIND,
    rules={FIELD_PATH: _allow_raise_floor},
)

allowed_edit = _RECIPE.allowed_edit
generate = _RECIPE.generate
read_inputs = _RECIPE.read_inputs
describe_change = _RECIPE.describe_change
