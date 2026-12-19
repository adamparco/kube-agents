"""Thin declarative `edit-manifest` recipe for `unbound-sa-automount`. Stdlib only."""

from __future__ import annotations

from agentic.verify.declarative_recipe import make_edit_recipe

KIND = "unbound-sa-automount"
API_VERSION = "v1"
OBJECT_KIND = "ServiceAccount"
FIELD_PATH = "automountServiceAccountToken"


def _allow_disable_automount(_path: tuple[str | int, ...], old: object, new: object) -> bool:
    return old is True and new is False


_RECIPE = make_edit_recipe(
    kind=KIND,
    api_version=API_VERSION,
    object_kind=OBJECT_KIND,
    rules={FIELD_PATH: _allow_disable_automount},
)

allowed_edit = _RECIPE.allowed_edit
generate = _RECIPE.generate
read_inputs = _RECIPE.read_inputs
describe_change = _RECIPE.describe_change
