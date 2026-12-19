"""Declarative capability and policy runtime (`kube-agents.capability/v1`)."""

from __future__ import annotations

from .blueprint import diff_blueprint, get_fact_value, load_blueprint, load_intent
from .criteria import (
    MergedCriteria,
    compute_criteria_revision,
    load_criteria_overlay_doc,
    merge_criteria,
    parse_set_assignment,
    tune_criteria,
)
from .loader import LoadedPack, discover_packs, get_pack, list_packs, merge_repo_extension, validate_all
from .runner import (
    execute_with_model,
    match_event,
    plan_run,
    sanitize_untrusted_text,
    should_report,
    wrap_untrusted_data,
)
from .schema import (
    BLUEPRINT_DIFF_SCHEMA,
    BLUEPRINT_SCHEMA,
    CAPABILITY_RESULT_SCHEMA,
    CAPABILITY_RUN_SCHEMA,
    CAPABILITY_SCHEMA,
    CRITERIA_OVERLAY_SCHEMA,
    CapabilityError,
    PackNotFoundError,
    PolicyViolationError,
    SchemaValidationError,
    validate_capability_manifest,
    validate_cron_expression,
)

__all__ = [
    "BLUEPRINT_DIFF_SCHEMA",
    "BLUEPRINT_SCHEMA",
    "CAPABILITY_RESULT_SCHEMA",
    "CAPABILITY_RUN_SCHEMA",
    "CAPABILITY_SCHEMA",
    "CRITERIA_OVERLAY_SCHEMA",
    "CapabilityError",
    "LoadedPack",
    "MergedCriteria",
    "PackNotFoundError",
    "PolicyViolationError",
    "SchemaValidationError",
    "compute_criteria_revision",
    "diff_blueprint",
    "discover_packs",
    "execute_with_model",
    "get_fact_value",
    "get_pack",
    "list_packs",
    "load_blueprint",
    "load_criteria_overlay_doc",
    "load_intent",
    "match_event",
    "merge_criteria",
    "merge_repo_extension",
    "parse_set_assignment",
    "plan_run",
    "sanitize_untrusted_text",
    "should_report",
    "tune_criteria",
    "validate_all",
    "validate_capability_manifest",
    "validate_cron_expression",
    "wrap_untrusted_data",
]
