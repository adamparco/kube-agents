"""Runtime bridge wiring P1 signals and P5 outcome ledger onto Session KV.

Reuses the existing persistent ``session_kv.db`` SQLite WAL database on the
``system-metadata`` PVC so installs need no extra database, PVC, or sidecar.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from agentic.capabilities import loader as cap_loader, runner as cap_runner, schema as cap_schema
from agentic.ledger import aggregator, evidence, refinement, schema as ledger_schema
from agentic.ledger.store import OutcomeStore
from agentic.signals.adapters import AdapterError, list_adapters
from agentic.signals.recorder import list_snapshots
from agentic.signals.schema import (
    DECISION_RATE_LIMITED,
    EMIT_ENVELOPE_DECISIONS,
    KIND_PR_EVENT,
    SELF_BRANCH_PREFIXES,
    STATE_FIRING,
    compute_episode_key,
    is_dns_label,
)
from agentic.signals.server import (
    ServerConfig,
    SignalProcessor,
    format_ingest_response,
    load_server_config,
)
from agentic.signals.storm import StormConfig, StormController

SIGNALS_CONFIG_FILE_ENV = "SIGNALS_CONFIG_FILE"
DEFAULT_SIGNALS_CONFIG_PATH = "/etc/kube-agents-signals/signals.yaml"
CAPABILITIES_DIR_ENV = "CAPABILITIES_DIR"
DEFAULT_CAPABILITIES_DIRS = (
    "/opt/data/profiles/platform/capabilities",
    "/opt/platform-template/capabilities",
)
PRIMARY_PR_GATE_PACKS = ("gke-change-impact-preflight", "iac-pr-risk-gate")
LEDGER_HOST_MONTHLY_USD_ENV = "VALUE_LEDGER_HOST_MONTHLY_USD"
MAX_SIGNAL_BODY_BYTES = 1_048_576
DEFAULT_SIGNAL_SKILL = "cross-plane-investigator"
SIGNAL_KIND_SKILLS: dict[str, str] = {
    "advisory": "impact-advisor",
    "pr-event": "change-impact-reviewer",
    "drift": "conformance-auditor",
}

_CACHE_LOCK = threading.Lock()
_STORE_CACHE: dict[str, OutcomeStore] = {}
_SIGNAL_CACHE: dict[tuple[str, str, float], tuple[ServerConfig, SignalProcessor]] = {}
_PACKS_CACHE: dict[str, dict[str, cap_loader.LoadedPack]] = {}


def reset_caches() -> None:
    """Clear cached OutcomeStore, SignalProcessor, and capability pack caches (for tests)."""
    with _CACHE_LOCK:
        _STORE_CACHE.clear()
        for _, proc in _SIGNAL_CACHE.values():
            proc.storm.close()
        _SIGNAL_CACHE.clear()
        _PACKS_CACHE.clear()


def default_host_monthly_usd() -> float:
    raw = os.environ.get(LEDGER_HOST_MONTHLY_USD_ENV, "").strip()
    if not raw:
        return float(aggregator.DEFAULT_HOST_MONTHLY_USD)
    try:
        val = float(raw)
        return val if val >= 0.0 else float(aggregator.DEFAULT_HOST_MONTHLY_USD)
    except ValueError:
        return float(aggregator.DEFAULT_HOST_MONTHLY_USD)


def get_outcome_store(db_path: str | Path) -> OutcomeStore:
    key = str(Path(db_path).resolve())
    with _CACHE_LOCK:
        store = _STORE_CACHE.get(key)
        if store is None:
            store = OutcomeStore(key)
            _STORE_CACHE[key] = store
        return store


def get_signal_runtime(
    db_path: str | Path,
    config_path: str | Path | None = None,
) -> tuple[ServerConfig, SignalProcessor]:
    resolved_db = str(Path(db_path).resolve())
    cfg_raw = str(config_path) if config_path else os.environ.get(SIGNALS_CONFIG_FILE_ENV, "").strip()
    if not cfg_raw and config_path is None and Path(DEFAULT_SIGNALS_CONFIG_PATH).is_file():
        cfg_raw = DEFAULT_SIGNALS_CONFIG_PATH
    cfg_mtime = 0.0
    if cfg_raw:
        try:
            cfg_mtime = Path(cfg_raw).stat().st_mtime
        except OSError:
            cfg_mtime = -1.0
    cache_key = (resolved_db, cfg_raw, cfg_mtime)
    with _CACHE_LOCK:
        cached = _SIGNAL_CACHE.get(cache_key)
        if cached is not None:
            return cached
        config = load_server_config(cfg_raw) if cfg_raw else ServerConfig()
        adapters_dirs = [Path(config.adapters_dir)] if config.adapters_dir else []
        snapshots_dirs = [Path(config.snapshots_dir)] if config.snapshots_dir else []
        storm_cfg = StormConfig(
            dedup_window_seconds=config.dedup_window_seconds,
            fold_window_seconds=config.fold_window_seconds,
            resolved_window_seconds=config.resolved_window_seconds,
            budget_per_hour=config.default_budget_per_hour,
            platform_only=config.platform_only,
            escalate_owned_critical=config.escalate_owned_critical,
            platform_namespaces=config.platform_namespaces,
            platform_owners=config.platform_owners,
        )
        storm = StormController(db_path=resolved_db, config=storm_cfg)
        processor = SignalProcessor(
            storm,
            repo_dir=config.repo_dir or None,
            routing_config=config.routing,
            snapshot_dir=config.snapshot_dir or None,
            adapters_dirs=adapters_dirs,
            snapshots_dirs=snapshots_dirs,
            default_profile=config.profile,
            default_delivery_mode=config.delivery_mode,
            default_context=config.kube_context,
        )
        stale_keys = [
            key
            for key in _SIGNAL_CACHE
            if key[0] == resolved_db and key[1] == cfg_raw and key[2] != cfg_mtime
        ]
        for stale in stale_keys:
            _, old_proc = _SIGNAL_CACHE.pop(stale)
            old_proc.storm.close()
        _SIGNAL_CACHE[cache_key] = (config, processor)
        return config, processor


def ingest_signal(
    db_path: str | Path,
    source: str,
    payload: Any,
    *,
    config_path: str | Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], int | None]:
    """Normalize, storm-control, and format an inbound webhook signal."""
    if not is_dns_label(source):
        raise AdapterError(f"invalid signal source name: {source!r}")
    config, processor = get_signal_runtime(db_path, config_path=config_path)
    src_cfg = config.sources.get(source)
    if src_cfg is not None:
        results = processor.process_payload(
            adapter_name=src_cfg.adapter,
            source=src_cfg.name,
            payload=payload,
            capture_live=bool(config.capture_live if src_cfg.capture_live is None else src_cfg.capture_live),
            budget_per_hour=src_cfg.budget_per_hour,
            platform_only=src_cfg.platform_only,
            fan_out_mode=src_cfg.fan_out_mode,
            context=src_cfg.kube_context,
            profile=src_cfg.profile,
            delivery_mode=src_cfg.delivery_mode,
        )
    else:
        if config.sources:
            raise AdapterError(f"unknown signal source: {source!r}")
        results = processor.process_payload(
            adapter_name=source,
            source=source,
            payload=payload,
            capture_live=bool(config.capture_live),
        )
    body = format_ingest_response(results)
    retry_after: int | None = None
    if results and all(entry.get("decision") == DECISION_RATE_LIMITED for entry in results):
        retry_after = max(int(entry.get("retry_after_seconds", 1)) for entry in results)
    return results, body, retry_after


def signal_stats(
    db_path: str | Path,
    *,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    config, processor = get_signal_runtime(db_path, config_path=config_path)
    return {
        "sources": sorted(config.sources),
        "adapters": [entry["name"] for entry in list_adapters(processor.adapters_dirs)],
        "snapshots": [entry["name"] for entry in list_snapshots(processor.snapshots_dirs)],
        "stats": processor.storm.stats(),
    }


def _resolve_capabilities_dir(builtin_dir: str | Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if builtin_dir is not None and str(builtin_dir).strip():
        candidates.append(Path(builtin_dir))
    env_dir = os.environ.get(CAPABILITIES_DIR_ENV, "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.extend(Path(p) for p in DEFAULT_CAPABILITIES_DIRS)
    candidates.append(cap_schema.default_builtin_dir())
    for cand in candidates:
        if cand.is_dir():
            return cand.resolve()
    return None


def get_capability_packs(builtin_dir: str | Path | None = None) -> dict[str, cap_loader.LoadedPack]:
    resolved = _resolve_capabilities_dir(builtin_dir)
    if resolved is None:
        return {}
    key = str(resolved)
    with _CACHE_LOCK:
        cached = _PACKS_CACHE.get(key)
        if cached is not None:
            return cached
        try:
            packs = cap_loader.discover_packs(builtin_dir=resolved, check_reference_files=False)
        except Exception:
            packs = {}
        _PACKS_CACHE[key] = packs
        return packs


def _pack_summary(pack: cap_loader.LoadedPack) -> dict[str, Any]:
    ver = pack.data.get("verification") or {}
    meta = pack.data.get("metadata") or {}
    return {
        "name": pack.name,
        "skill": str(pack.data.get("skill") or DEFAULT_SIGNAL_SKILL),
        "mode": str(ver.get("mode") or "advisory"),
        "proactive_issue": bool(meta.get("proactive_issue")),
    }


def match_packs_for_signal(
    signal: dict[str, Any],
    *,
    builtin_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return ordered built-in capability packs matching a normalized signal."""
    packs = get_capability_packs(builtin_dir)
    if not packs:
        return []
    kind = str(signal.get("kind") or "").strip().lower()
    if kind == "pr-event":
        ordered: list[dict[str, Any]] = []
        seen: set[str] = set()
        for name in PRIMARY_PR_GATE_PACKS:
            if name in packs:
                ordered.append(_pack_summary(packs[name]))
                seen.add(name)
        for name in sorted(packs):
            if name not in seen and packs[name].data.get("triggers", {}).get("pr") is True:
                ordered.append(_pack_summary(packs[name]))
        return ordered
    try:
        raw_matches = cap_runner.match_event(signal, packs)
    except Exception:
        return []

    def _specificity(item: dict[str, Any]) -> tuple[int, str]:
        rules = [r.get("rule") or {} for r in item.get("matched_rules") or []]
        has_state_or_reason = any(
            rule.get("reason") or rule.get("reasons") or rule.get("state") for rule in rules
        )
        return (0 if has_state_or_reason else 1, str(item.get("name") or ""))

    raw_matches.sort(key=_specificity)
    return [_pack_summary(packs[m["name"]]) for m in raw_matches if m.get("name") in packs]


def dispatchable_entries(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for entry in results:
        if entry.get("decision") not in EMIT_ENVELOPE_DECISIONS:
            continue
        sig = entry.get("signal") or {}
        if str(sig.get("kind") or "").strip().lower() == KIND_PR_EVENT:
            if str(sig.get("state") or "").strip().lower() != STATE_FIRING:
                continue
            labels = sig.get("labels") or {}
            head_ref = str(labels.get("head_ref") or (sig.get("target") or {}).get("workload") or "")
            if head_ref.startswith(SELF_BRANCH_PREFIXES):
                repo = str(labels.get("repo") or "").strip().lower()
                head_repo = str(labels.get("head_repo") or "").strip().lower()
                if not head_repo or not repo or head_repo == repo:
                    continue
        kept.append(entry)
    return kept


def has_recent_pr_event(
    db_path: str | Path | None,
    repo: str,
    pr_number: int | str,
    head_sha: str,
    *,
    max_age_seconds: float = 900.0,
    now: float | None = None,
) -> bool:
    """Return True if a firing ``pr-event`` for ``repo#pr@sha`` was recorded recently.

    Checks both GitHub (``#``) and GitLab (``!``) ``dedupe_id`` templates across
    every active ``pr-event`` source name in ``episodes`` using a strictly
    read-only SQLite connection so the periodic ``pr_risk_gate`` sweep can skip
    in-flight push reviews without duplicating LLM cards or creating files.
    """
    if not db_path or not repo or not head_sha:
        return False
    path = Path(db_path)
    if not path.is_file():
        return False
    cutoff = (time.time() if now is None else float(now)) - max(0.0, float(max_age_seconds))
    dedupe_ids = (f"{repo}#{pr_number}@{head_sha}", f"{repo}!{pr_number}@{head_sha}")
    try:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=2.0)
        try:
            sources = [
                str(row[0])
                for row in conn.execute(
                    "SELECT DISTINCT source FROM episodes WHERE kind = ? AND state = ? AND last_seen >= ?",
                    (KIND_PR_EVENT, STATE_FIRING, cutoff),
                ).fetchall()
                if row and row[0]
            ]
            if not sources:
                return False
            keys = [compute_episode_key(KIND_PR_EVENT, src, did) for src in sources for did in dedupe_ids]
            placeholders = ",".join("?" for _ in keys)
            row = conn.execute(
                f"SELECT 1 FROM episodes WHERE episode_key IN ({placeholders}) AND state = ? AND parent_episode_key = '' AND last_seen >= ? LIMIT 1",
                (*keys, STATE_FIRING, cutoff),
            ).fetchone()
            return row is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def skill_for_signal(signal: dict[str, Any], matches: list[dict[str, Any]] | None = None) -> str:
    kind = str(signal.get("kind") or "").strip().lower()
    if kind == "pr-event":
        return "change-impact-reviewer"
    if matches:
        return str(matches[0].get("skill") or DEFAULT_SIGNAL_SKILL)
    return SIGNAL_KIND_SKILLS.get(kind, DEFAULT_SIGNAL_SKILL)


def value_summary(db_path: str | Path, days: int | None = None, host_monthly_usd: float | None = None) -> dict[str, Any]:
    window = aggregator.DEFAULT_SUMMARY_DAYS if days is None else int(days)
    if window < ledger_schema.MIN_WINDOW_DAYS or window > ledger_schema.MAX_WINDOW_DAYS:
        raise ledger_schema.ValidationError(
            f"days must be between {ledger_schema.MIN_WINDOW_DAYS} and {ledger_schema.MAX_WINDOW_DAYS}"
        )
    host_cost = default_host_monthly_usd() if host_monthly_usd is None else float(host_monthly_usd)
    if host_cost < 0.0:
        raise ledger_schema.ValidationError("host_monthly_usd must be >= 0")
    store = get_outcome_store(db_path)
    return aggregator.summarize_outcomes(store, days=window, host_monthly_usd=host_cost)


def value_export(db_path: str | Path, fmt: str, days: int | None = None) -> tuple[str, str]:
    summary = value_summary(db_path, days=days)
    if fmt == "csv":
        return "text/csv; charset=utf-8", aggregator.format_csv(summary)
    if fmt == "md":
        return "text/markdown; charset=utf-8", aggregator.format_markdown(summary)
    raise ledger_schema.ValidationError(f"unsupported export format: {fmt}")


def value_refinements(db_path: str | Path, days: int | None = None) -> dict[str, Any]:
    window = aggregator.DEFAULT_SUMMARY_DAYS if days is None else int(days)
    if window < ledger_schema.MIN_WINDOW_DAYS or window > ledger_schema.MAX_WINDOW_DAYS:
        raise ledger_schema.ValidationError(
            f"days must be between {ledger_schema.MIN_WINDOW_DAYS} and {ledger_schema.MAX_WINDOW_DAYS}"
        )
    store = get_outcome_store(db_path)
    return refinement.detect_refinements(store, days=window)


def value_evidence(db_path: str | Path, run_id: str, fmt: str = "json") -> tuple[str, Any] | None:
    store = get_outcome_store(db_path)
    record = store.get_run(run_id)
    if record is None:
        return None
    packet = evidence.build_evidence_packet(record)
    if fmt == "md":
        return "text/markdown; charset=utf-8", evidence.format_evidence_markdown(packet)
    return "application/json; charset=utf-8", packet


def value_record(db_path: str | Path, payload: Any) -> dict[str, Any]:
    store = get_outcome_store(db_path)
    result = store.record(payload)
    return {"run_id": result["run_id"], "action": result["action"]}
