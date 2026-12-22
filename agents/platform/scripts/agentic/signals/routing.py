"""Ownership routing: annotation -> label -> CODEOWNERS -> routing default -> none."""

from __future__ import annotations

import copy
import re
import threading
from pathlib import Path
from typing import Any

import yaml
from agentic.signals.schema import (
    MAX_LABEL_VALUE_LEN,
    OWNER_SOURCE_ANNOTATION,
    OWNER_SOURCE_CODEOWNERS,
    OWNER_SOURCE_DEFAULT,
    OWNER_SOURCE_LABEL,
    empty_owner,
    sanitize_text,
)

ANNOTATION_OWNER_KEYS = (
    "kube-agents.x-k8s.io/owner",
    "kubeagents.x-k8s.io/owner",
    "kube-agents.x-k8s.io/team",
    "kubeagents.x-k8s.io/team",
    "owner.team",
    "owner",
    "team",
    "backstage.io/owner",
)
ANNOTATION_CHANNEL_KEYS = (
    "kube-agents.x-k8s.io/channel",
    "kubeagents.x-k8s.io/channel",
    "owner.channel",
    "channel",
    "slack-channel",
)
ANNOTATION_CONTACTS_KEYS = (
    "kube-agents.x-k8s.io/contacts",
    "kubeagents.x-k8s.io/contacts",
    "owner.contacts",
    "contacts",
)
ANNOTATION_PATH_KEYS = (
    "config.kubernetes.io/path",
    "kubeagents.x-k8s.io/source-path",
    "gitops.path",
    "source_path",
)

LABEL_OWNER_KEYS = (
    "kube-agents.x-k8s.io/owner",
    "kubeagents.x-k8s.io/owner",
    "kube-agents.x-k8s.io/team",
    "kubeagents.x-k8s.io/team",
    "owner-team",
    "owner",
    "team",
    "squad",
)
LABEL_CHANNEL_KEYS = (
    "kube-agents.x-k8s.io/channel",
    "kubeagents.x-k8s.io/channel",
    "channel",
)
LABEL_CONTACTS_KEYS = (
    "kube-agents.x-k8s.io/contacts",
    "kubeagents.x-k8s.io/contacts",
    "contacts",
)

CODEOWNERS_CANDIDATES = (
    ".github/CODEOWNERS",
    "CODEOWNERS",
    "docs/CODEOWNERS",
    ".gitlab/CODEOWNERS",
    ".gitea/CODEOWNERS",
    ".bitbucket/CODEOWNERS",
)
REPO_ROUTING_REL_PATH = ".kube-agents/routing.yaml"

COMMENT_PREFIX = "#"
SECTION_OPEN = "["
CONTACT_SPLIT_RE = re.compile(r"[\s,]+")
OWNER_HANDLE_PREFIX = "@"
TEAM_GROUP_PREFIX = "group:"
GLOB_DOUBLE_STAR = "**"
GLOB_SINGLE_STAR = "*"
GLOB_QUESTION = "?"
PATH_SEP = "/"
DOUBLE_STAR_REGEX = ".*"
DOUBLE_STAR_DIR_REGEX = "(?:.*/)?"
SINGLE_STAR_REGEX = "[^/]*"
QUESTION_REGEX = "[^/]"
MAX_CONTACTS = 16
MAX_FILE_CACHE_ENTRIES = 512

_ROUTING_CACHE_LOCK = threading.Lock()
_ROUTING_CONFIG_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}
_CODEOWNERS_CACHE: dict[str, tuple[tuple[int, int], list[tuple[re.Pattern[str], list[str]]]]] = {}


def _stat_signature(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    return (int(st.st_mtime_ns), int(st.st_size))


def _load_routing_config_cached(path: str | Path | None) -> dict[str, Any]:
    if path is None or str(path).strip() == "":
        return {}
    file_path = Path(path)
    sig = _stat_signature(file_path)
    if sig is None:
        return {}
    key = str(file_path.resolve())
    with _ROUTING_CACHE_LOCK:
        cached = _ROUTING_CONFIG_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]
    raw = yaml.safe_load(file_path.read_text(encoding="utf-8"))
    parsed = raw if isinstance(raw, dict) else {}
    with _ROUTING_CACHE_LOCK:
        if len(_ROUTING_CONFIG_CACHE) >= MAX_FILE_CACHE_ENTRIES:
            _ROUTING_CONFIG_CACHE.clear()
        _ROUTING_CONFIG_CACHE[key] = (sig, parsed)
    return parsed


def load_routing_config(path: str | Path | None) -> dict[str, Any]:
    """Load an optional routing YAML file into a dict (cached by path and mtime)."""
    parsed = _load_routing_config_cached(path)
    return copy.deepcopy(parsed) if parsed else {}


def _load_codeowners_cached(path: Path) -> list[tuple[re.Pattern[str], list[str]]]:
    sig = _stat_signature(path)
    if sig is None:
        return []
    key = str(path.resolve())
    with _ROUTING_CACHE_LOCK:
        cached = _CODEOWNERS_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]
    try:
        rules = parse_codeowners(path.read_text(encoding="utf-8"))
    except OSError:
        return []
    with _ROUTING_CACHE_LOCK:
        if len(_CODEOWNERS_CACHE) >= MAX_FILE_CACHE_ENTRIES:
            _CODEOWNERS_CACHE.clear()
        _CODEOWNERS_CACHE[key] = (sig, rules)
    return rules


def _first_present(mapping: dict[str, str], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = mapping.get(key)
        if val is not None and str(val).strip():
            return sanitize_text(val, MAX_LABEL_VALUE_LEN)
    return ""


def _parse_contacts(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        tokens = [sanitize_text(item, MAX_LABEL_VALUE_LEN) for item in raw]
    else:
        tokens = [sanitize_text(part, MAX_LABEL_VALUE_LEN) for part in CONTACT_SPLIT_RE.split(str(raw))]
    deduped: list[str] = []
    for token in tokens:
        if token and token not in deduped:
            deduped.append(token)
        if len(deduped) >= MAX_CONTACTS:
            break
    return deduped


def _normalize_team_name(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.lower().startswith(TEAM_GROUP_PREFIX):
        cleaned = cleaned[len(TEAM_GROUP_PREFIX) :]
    cleaned = cleaned.removeprefix(OWNER_HANDLE_PREFIX)
    return sanitize_text(cleaned, MAX_LABEL_VALUE_LEN)


def _owner_from_metadata(
    mapping: dict[str, str],
    owner_keys: tuple[str, ...],
    channel_keys: tuple[str, ...],
    contacts_keys: tuple[str, ...],
    source: str,
) -> dict[str, Any] | None:
    raw_owner = _first_present(mapping, owner_keys)
    channel = _first_present(mapping, channel_keys)
    contacts = _parse_contacts(_first_present(mapping, contacts_keys))
    if not raw_owner and not contacts and not channel:
        return None
    team = _normalize_team_name(raw_owner) if raw_owner else ""
    if not contacts and raw_owner:
        contacts = [raw_owner]
    return {
        "team": team,
        "channel": channel,
        "contacts": contacts,
        "source": source,
    }


def _compile_codeowners_pattern(pattern: str) -> re.Pattern[str]:
    anchored = pattern.startswith(PATH_SEP)
    dir_only = pattern.endswith(PATH_SEP)
    body = pattern.strip(PATH_SEP)
    has_slash = PATH_SEP in body
    parts: list[str] = []
    idx = 0
    length = len(body)
    while idx < length:
        if body[idx : idx + len(GLOB_DOUBLE_STAR)] == GLOB_DOUBLE_STAR:
            if idx + len(GLOB_DOUBLE_STAR) < length and body[idx + len(GLOB_DOUBLE_STAR)] == PATH_SEP:
                parts.append(DOUBLE_STAR_DIR_REGEX)
                idx += len(GLOB_DOUBLE_STAR) + 1
            else:
                parts.append(DOUBLE_STAR_REGEX)
                idx += len(GLOB_DOUBLE_STAR)
        elif body[idx] == GLOB_SINGLE_STAR:
            parts.append(SINGLE_STAR_REGEX)
            idx += 1
        elif body[idx] == GLOB_QUESTION:
            parts.append(QUESTION_REGEX)
            idx += 1
        else:
            parts.append(re.escape(body[idx]))
            idx += 1
    regex_body = "".join(parts)
    prefix = "^" if (anchored or has_slash) else "(?:^|/)"
    if dir_only:
        suffix = "/.*$" if body else "$"
    else:
        suffix = "(?:/.*)?$" if body else "$"
    if pattern == GLOB_SINGLE_STAR:
        return re.compile("^.*$")
    return re.compile(f"{prefix}{regex_body}{suffix}")


def parse_codeowners(text: str) -> list[tuple[re.Pattern[str], list[str]]]:
    """Parse a CODEOWNERS file into ordered (compiled_pattern, owners) rules."""
    rules: list[tuple[re.Pattern[str], list[str]]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith((COMMENT_PREFIX, SECTION_OPEN)):
            continue
        if f" {COMMENT_PREFIX}" in line:
            line = line.split(f" {COMMENT_PREFIX}", 1)[0].strip()
        if not line:
            continue
        tokens = line.split()
        if not tokens:
            continue
        pattern = tokens[0]
        owners = _parse_contacts(tokens[1:])
        rules.append((_compile_codeowners_pattern(pattern), owners))
    return rules


def find_codeowners_file(
    repo_dir: str | Path | None, override_path: str | Path | None = None
) -> Path | None:
    """Locate the first existing CODEOWNERS file under repo_dir."""
    if override_path:
        candidate = Path(override_path)
        if candidate.is_file():
            return candidate
    if not repo_dir:
        return None
    root = Path(repo_dir)
    if not root.is_dir():
        return None
    for rel in CODEOWNERS_CANDIDATES:
        candidate = root / rel
        if candidate.is_file():
            return candidate
    return None


def _candidate_repo_paths(signal: dict[str, Any]) -> tuple[list[str], list[str]]:
    target = signal.get("target", {})
    annotations = signal.get("annotations", {})
    labels = signal.get("labels", {})
    explicit: list[str] = []
    for key in ANNOTATION_PATH_KEYS:
        val = annotations.get(key) or labels.get(key)
        if val:
            cleaned = str(val).lstrip(PATH_SEP)
            if cleaned and cleaned not in explicit:
                explicit.append(cleaned)
    inferred: list[str] = []
    cluster = str(target.get("cluster", "")).strip()
    namespace = str(target.get("namespace", "")).strip()
    workload = str(target.get("workload", "") or target.get("name", "")).strip()
    if cluster and namespace and workload:
        inferred.append(f"clusters/{cluster}/namespaces/{namespace}/{workload}")
        inferred.append(f"clusters/{cluster}/{namespace}/{workload}")
    if namespace and workload:
        inferred.append(f"namespaces/{namespace}/{workload}")
        inferred.append(f"apps/{namespace}/{workload}")
        inferred.append(f"{namespace}/{workload}")
    if cluster and namespace:
        inferred.append(f"clusters/{cluster}/namespaces/{namespace}")
        inferred.append(f"clusters/{cluster}/{namespace}")
    if namespace:
        inferred.append(f"namespaces/{namespace}")
        inferred.append(f"apps/{namespace}")
        inferred.append(namespace)
    if workload:
        inferred.append(f"services/{workload}")
        inferred.append(f"workloads/{workload}")
    if cluster:
        inferred.append(f"clusters/{cluster}")
    deduped: list[str] = []
    for entry in inferred:
        if entry and entry not in deduped:
            deduped.append(entry)
    return explicit, deduped


def _last_rule_match(
    rules: list[tuple[re.Pattern[str], list[str]]], candidate: str
) -> tuple[int, list[str]]:
    best_idx = -1
    best_owners: list[str] = []
    for idx, (pattern, owners) in enumerate(rules):
        if pattern.search(candidate):
            best_idx = idx
            best_owners = owners
    return best_idx, best_owners


def _match_codeowners(
    rules: list[tuple[re.Pattern[str], list[str]]],
    explicit_paths: list[str],
    inferred_paths: list[str],
    repo_dir: str | Path | None = None,
) -> list[str]:
    for candidate in explicit_paths:
        _, owners = _last_rule_match(rules, candidate)
        if owners:
            return owners
    if repo_dir:
        root = Path(repo_dir)
        existing = [path for path in inferred_paths if (root / path).exists()]
        if existing:
            inferred_paths = existing
    # Prefer the highest-precedence (latest) CODEOWNERS rule matching any inferred path
    # so a leading catch-all `*` on one synthetic path does not shadow a specific rule.
    best_idx = -1
    best_owners: list[str] = []
    for candidate in inferred_paths:
        idx, owners = _last_rule_match(rules, candidate)
        if idx > best_idx and owners:
            best_idx = idx
            best_owners = owners
    return best_owners


def _route_matches(match_cfg: dict[str, Any], signal: dict[str, Any]) -> bool:
    target = signal.get("target", {})
    labels = signal.get("labels", {})
    for key in ("kind", "source", "adapter", "severity", "reason"):
        expected = match_cfg.get(key)
        if expected is not None and str(signal.get(key, "")).lower() != str(expected).lower():
            return False
    for key in ("project", "location", "cluster", "namespace", "workload", "node"):
        expected = match_cfg.get(key)
        if expected is not None and str(target.get(key, "")).lower() != str(expected).lower():
            return False
    label_match = match_cfg.get("labels")
    if isinstance(label_match, dict):
        for lk, lv in label_match.items():
            if str(labels.get(lk, "")).lower() != str(lv).lower():
                return False
    return True


def _owner_from_routing_entry(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    team = _normalize_team_name(str(entry.get("team", "")))
    channel = sanitize_text(entry.get("channel", ""), MAX_LABEL_VALUE_LEN)
    contacts = _parse_contacts(entry.get("contacts"))
    if not team and not channel and not contacts:
        return None
    return {
        "team": team,
        "channel": channel,
        "contacts": contacts,
        "source": OWNER_SOURCE_DEFAULT,
    }


def _enrich_team_channel(owner: dict[str, Any], routing_cfg: dict[str, Any]) -> dict[str, Any]:
    if owner.get("channel") or not owner.get("team"):
        return owner
    teams = routing_cfg.get("teams")
    if not isinstance(teams, dict):
        return owner
    team_cfg = teams.get(owner["team"])
    if isinstance(team_cfg, dict):
        channel = sanitize_text(team_cfg.get("channel", ""), MAX_LABEL_VALUE_LEN)
        if channel:
            owner = dict(owner)
            owner["channel"] = channel
        if not owner.get("contacts") and team_cfg.get("contacts"):
            owner = dict(owner)
            owner["contacts"] = _parse_contacts(team_cfg["contacts"])
    return owner


def resolve_owner(
    signal: dict[str, Any],
    *,
    repo_dir: str | Path | None = None,
    routing_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve owner using annotation -> label -> CODEOWNERS -> routing default -> none."""
    cfg = dict(routing_config) if isinstance(routing_config, dict) else {}
    if not cfg and repo_dir:
        cfg = _load_routing_config_cached(Path(repo_dir) / REPO_ROUTING_REL_PATH)

    annotations = signal.get("annotations", {})
    labels = signal.get("labels", {})
    if isinstance(annotations, dict):
        from_ann = _owner_from_metadata(
            annotations,
            ANNOTATION_OWNER_KEYS,
            ANNOTATION_CHANNEL_KEYS,
            ANNOTATION_CONTACTS_KEYS,
            OWNER_SOURCE_ANNOTATION,
        )
        if from_ann is not None:
            return _enrich_team_channel(from_ann, cfg)

    if isinstance(labels, dict):
        from_lbl = _owner_from_metadata(
            labels,
            LABEL_OWNER_KEYS,
            LABEL_CHANNEL_KEYS,
            LABEL_CONTACTS_KEYS,
            OWNER_SOURCE_LABEL,
        )
        if from_lbl is not None:
            return _enrich_team_channel(from_lbl, cfg)

    codeowners_file = find_codeowners_file(repo_dir, cfg.get("codeowners_path"))
    if codeowners_file is not None:
        rules = _load_codeowners_cached(codeowners_file)
        if rules:
            explicit_paths, inferred_paths = _candidate_repo_paths(signal)
            contacts = _match_codeowners(
                rules, explicit_paths, inferred_paths, repo_dir=repo_dir
            )
            if contacts:
                owner = {
                    "team": _normalize_team_name(contacts[0]),
                    "channel": "",
                    "contacts": contacts,
                    "source": OWNER_SOURCE_CODEOWNERS,
                }
                return _enrich_team_channel(owner, cfg)

    routes = cfg.get("routes")
    if isinstance(routes, list):
        for route in routes:
            if not isinstance(route, dict):
                continue
            match_cfg = route.get("match")
            if isinstance(match_cfg, dict) and _route_matches(match_cfg, signal):
                matched = _owner_from_routing_entry(route.get("owner", route))
                if matched is not None:
                    return _enrich_team_channel(matched, cfg)

    default_owner = _owner_from_routing_entry(cfg.get("default"))
    if default_owner is not None:
        return _enrich_team_channel(default_owner, cfg)

    return empty_owner()
