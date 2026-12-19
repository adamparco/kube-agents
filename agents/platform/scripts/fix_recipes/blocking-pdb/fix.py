"""Thin declarative `edit-manifest` recipe for `blocking-pdb`. Stdlib only."""

from __future__ import annotations

from agentic.verify.declarative_recipe import (
    is_strict_int,
    make_edit_recipe,
    parse_percent,
)

KIND = "blocking-pdb"
API_VERSION = "policy/v1"
OBJECT_KIND = "PodDisruptionBudget"
MIN_AVAILABLE_PATH = "spec.minAvailable"
MAX_UNAVAILABLE_PATH = "spec.maxUnavailable"
MIN_ALLOWED_MIN_AVAILABLE = 1
MIN_OLD_MIN_AVAILABLE = 2
MAX_ALLOWED_MAX_UNAVAILABLE = 2
MAX_ALLOWED_MAX_UNAVAILABLE_PCT = 50


def _allow_min_available(_path: tuple[str | int, ...], old: object, new: object) -> bool:
    if is_strict_int(old) and is_strict_int(new):
        return old >= MIN_OLD_MIN_AVAILABLE and MIN_ALLOWED_MIN_AVAILABLE <= new < old
    old_pct = parse_percent(old)
    new_pct = parse_percent(new)
    if old_pct is not None and new_pct is not None:
        return MIN_ALLOWED_MIN_AVAILABLE <= new_pct < old_pct
    return False


def _allow_max_unavailable(_path: tuple[str | int, ...], old: object, new: object) -> bool:
    if is_strict_int(old) and is_strict_int(new):
        return old == 0 and 1 <= new <= MAX_ALLOWED_MAX_UNAVAILABLE
    old_pct = parse_percent(old)
    new_pct = parse_percent(new)
    if old_pct is not None and new_pct is not None:
        return old_pct == 0 and 1 <= new_pct <= MAX_ALLOWED_MAX_UNAVAILABLE_PCT
    return False


_RECIPE = make_edit_recipe(
    kind=KIND,
    api_version=API_VERSION,
    object_kind=OBJECT_KIND,
    rules={
        MIN_AVAILABLE_PATH: _allow_min_available,
        MAX_UNAVAILABLE_PATH: _allow_max_unavailable,
    },
)

allowed_edit = _RECIPE.allowed_edit
generate = _RECIPE.generate
read_inputs = _RECIPE.read_inputs
describe_change = _RECIPE.describe_change
