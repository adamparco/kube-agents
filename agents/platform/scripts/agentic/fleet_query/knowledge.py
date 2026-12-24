"""Cached read-only reader and parser for authoritative GKE, OpenVEX, Terraform, and CRD metadata."""

from __future__ import annotations

import html
import json
import os
import re
import shlex
import threading
import time
from collections.abc import Callable
from html.parser import HTMLParser
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import yaml

from . import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
    EXIT_OK,
    FLEET_QUERY_SCHEMA,
    MILLISECONDS_PER_SECOND,
    UTF8_ENCODING,
    CommandReceipt,
    FleetQueryError,
    InvalidQueryError,
    PolicyRefusedError,
    truncate_text,
    utc_now_iso,
)
from ..receipts import receipt_bundle
from .cache import DEFAULT_CACHE_TTL_SECONDS, FileTTLCache
from .discovery import CommandRunner, KUBECTL_BIN, run_subprocess

KIND_BULLETIN = "bulletin"
KIND_OPENVEX = "openvex"
KIND_TF_SCHEMA = "tf-schema"
KIND_CRD_SCHEMA = "crd-schema"
SUPPORTED_KINDS = (KIND_BULLETIN, KIND_OPENVEX, KIND_TF_SCHEMA, KIND_CRD_SCHEMA)

HTTPS_SCHEME = "https"
HTTPS_DEFAULT_PORT = 443
USERINFO_SEPARATOR = "@"
MAX_REDIRECTS = 3
REDIRECT_STATUSES = frozenset(
    {
        int(HTTPStatus.MOVED_PERMANENTLY),
        int(HTTPStatus.FOUND),
        int(HTTPStatus.SEE_OTHER),
        int(HTTPStatus.TEMPORARY_REDIRECT),
        int(HTTPStatus.PERMANENT_REDIRECT),
    }
)
HTTP_OK_MIN = int(HTTPStatus.OK)
HTTP_OK_MAX = int(HTTPStatus.MULTIPLE_CHOICES)
MAX_KNOWLEDGE_BYTES = 20 * 1024 * 1024
MAX_LOCAL_SCHEMA_BYTES = 100 * 1024 * 1024
HTTP_CHUNK_BYTES = 65_536
HTTP_CONNECT_TIMEOUT_SECONDS = 3.0
SANDBOX_FETCH_BUDGET_SECONDS = 10.0
CREDENTIAL_PROXY_URL_ENV = "CREDENTIAL_PROXY_URL"
CACHE_NAMESPACE_KNOWLEDGE = "knowledge"
RULE_URL_REFUSED = "knowledge.url-refused"

ALLOWLISTED_KNOWLEDGE_HOSTS = frozenset({"cloud.google.com", "docs.cloud.google.com"})
DEFAULT_GKE_BULLETIN_FEED_URL = "https://docs.cloud.google.com/feeds/gke-security-bulletins.xml"
CRD_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.-]*\Z")
KUBECTL_GET = "get"
KUBECTL_CRD_PREFIX = "crd/"
KUBECTL_OUTPUT_FLAG = "-o"
KUBECTL_OUTPUT_JSON = "json"
JSON_OBJECT_PREFIX = "{"
JSON_ARRAY_PREFIX = "["
XML_UNSAFE_MARKERS = ("<!doctype", "<!entity")
MAX_FEED_DEPTH = 64
MAX_FEED_ELEMENTS = 100_000
CVE_PATTERN = re.compile(r"\bCVE-\d{4}-\d{4,7}\b")
GCP_BULLETIN_ID_PATTERN = re.compile(r"\bGCP-\d{4}-\d{3,4}\b")
SEVERITY_PATTERN = re.compile(r"\b(Critical|High|Medium|Low)\b")
HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
WHITESPACE_PATTERN = re.compile(r"\s+")
HTML_HEADING_PATTERN = re.compile(r"<(h[23])[^>]*>(.*?)</\1>", re.IGNORECASE | re.DOTALL)
SUMMARY_EXCERPT_CHARS = 4000
GKE_VERSION_PATTERN = re.compile(r"\b1\.\d{2}\.\d+(?:-gke\.\d+)?\b")
LOCAL_FILE_RECEIPT_PREFIX = "read-file "
DESCRIPTION_EXCERPT_CHARS = 240
MAX_CRD_DEPTH = 12
MAX_CRD_FIELDS = 2000
MAX_TF_DEPTH = 12
IMMUTABLE_CEL_MARKER = "oldSelf"


def validate_knowledge_url(url: str) -> str:
    """Ensure *url* uses HTTPS on an allowlisted host with no embedded credentials or alternate port."""
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != HTTPS_SCHEME:
        raise PolicyRefusedError(f"Only {HTTPS_SCHEME} URLs are allowed for knowledge fetch.", rule_id=RULE_URL_REFUSED)
    if USERINFO_SEPARATOR in parsed.netloc:
        raise PolicyRefusedError("URLs with embedded userinfo are refused.", rule_id=RULE_URL_REFUSED)
    host = (parsed.hostname or "").lower()
    if host not in ALLOWLISTED_KNOWLEDGE_HOSTS:
        raise PolicyRefusedError(
            f"Host {host!r} is not in allowlisted knowledge hosts ({sorted(ALLOWLISTED_KNOWLEDGE_HOSTS)}).",
            rule_id=RULE_URL_REFUSED,
        )
    if parsed.port is not None and parsed.port != HTTPS_DEFAULT_PORT:
        raise PolicyRefusedError(f"Only port {HTTPS_DEFAULT_PORT} is allowed for knowledge fetch.", rule_id=RULE_URL_REFUSED)
    return cleaned


def _default_http_session_factory() -> Any:
    import requests

    session = requests.Session()
    # Keep max_redirects >= 1 because requests raises TooManyRedirects even when
    # allow_redirects=False if max_redirects == 0; redirects are validated manually below.
    session.max_redirects = 1
    return session


def _session_get_bounded(session: Any, url: str, *, timeout_seconds: float, custom_session: bool) -> Any:
    """Issue a streaming GET bounded by total wall time (guards multi-IP SYN drops in egress-restricted sandboxes)."""
    if custom_session:
        return session.get(url, timeout=timeout_seconds, allow_redirects=False, stream=True)
    in_sandbox = bool(os.environ.get(CREDENTIAL_PROXY_URL_ENV, "").strip())
    budget = min(timeout_seconds, SANDBOX_FETCH_BUDGET_SECONDS) if in_sandbox else timeout_seconds
    connect_timeout = min(HTTP_CONNECT_TIMEOUT_SECONDS, budget)
    outcome: dict[str, Any] = {}

    def _run() -> None:
        try:
            outcome["resp"] = session.get(url, timeout=(connect_timeout, budget), allow_redirects=False, stream=True)
        except Exception as exc:
            outcome["exc"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout=budget)
    if worker.is_alive():
        hint = " (direct outbound HTTPS is blocked in the sandbox; use developer_knowledge MCP or --input <file>)" if in_sandbox else ""
        raise FleetQueryError(f"TimeoutError fetching {url} after {budget:.1f}s{hint}")
    if "exc" in outcome:
        exc = outcome["exc"]
        hint = " (if running in an egress-restricted sandbox, use developer_knowledge MCP or --input <file>)" if in_sandbox else ""
        raise FleetQueryError(f"{type(exc).__name__} fetching {url}{hint}") from exc
    return outcome["resp"]


def _fetch_allowlisted_url(
    url: str,
    *,
    timeout_seconds: float,
    session_factory: Callable[[], Any] | None,
) -> tuple[bytes, str, CommandReceipt]:
    current = validate_knowledge_url(url)
    session = session_factory() if session_factory else _default_http_session_factory()
    started = time.monotonic()
    for _hop in range(MAX_REDIRECTS + 1):
        try:
            response = _session_get_bounded(
                session, current, timeout_seconds=timeout_seconds, custom_session=session_factory is not None
            )
        except FleetQueryError:
            raise
        except Exception as exc:
            raise FleetQueryError(f"{type(exc).__name__} fetching {current}") from exc
        status = int(getattr(response, "status_code", 0))
        if status in REDIRECT_STATUSES:
            location = (getattr(response, "headers", {}) or {}).get("Location") or (
                getattr(response, "headers", {}) or {}
            ).get("location")
            if not location:
                raise FleetQueryError(f"Redirect ({status}) without Location header from {current}")
            current = validate_knowledge_url(urljoin(current, str(location)))
            continue
        if not (HTTP_OK_MIN <= status < HTTP_OK_MAX):
            raise FleetQueryError(f"HTTP {status} fetching {current}")
        chunks: list[bytes] = []
        total = 0
        iter_content = getattr(response, "iter_content", None)
        if callable(iter_content):
            for chunk in iter_content(chunk_size=HTTP_CHUNK_BYTES):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_KNOWLEDGE_BYTES:
                    raise FleetQueryError(f"Response from {current} exceeds {MAX_KNOWLEDGE_BYTES} bytes")
                chunks.append(chunk)
            body = b"".join(chunks)
        else:
            raw = getattr(response, "content", b"")
            body = raw.encode(UTF8_ENCODING) if isinstance(raw, str) else raw
            if len(body) > MAX_KNOWLEDGE_BYTES:
                raise FleetQueryError(f"Response from {current} exceeds {MAX_KNOWLEDGE_BYTES} bytes")
        duration_ms = int(round((time.monotonic() - started) * MILLISECONDS_PER_SECOND))
        receipt = CommandReceipt.capture(
            command=f"GET {current}",
            exit_code=EXIT_OK,
            output=None if status == HTTPStatus.PARTIAL_CONTENT else body,
            duration_ms=duration_ms,
        )
        return body, current, receipt
    raise FleetQueryError(f"Exceeded max redirects ({MAX_REDIRECTS}) fetching {url}")


def _strip_html(text: str) -> str:
    unescaped = html.unescape(text)
    plain = HTML_TAG_PATTERN.sub(" ", unescaped)
    return WHITESPACE_PATTERN.sub(" ", plain).strip()


def _extract_cves(text: str) -> list[str]:
    return sorted(set(CVE_PATTERN.findall(text)))


def _extract_severity(text: str) -> str:
    match = SEVERITY_PATTERN.search(text)
    return match.group(1).lower() if match else ""


class _FeedParseError(ValueError):
    """Raised when Atom/RSS feed markup exceeds bounds or cannot be parsed."""


class _SafeFeedParser(HTMLParser):
    """Entity-safe, stdlib-only Atom/RSS parser avoiding Python's `xml` package.

    Python's `HTMLParser` does not fetch external DTDs or expand custom XML
    entities, eliminating XXE and entity-expansion risks without third-party
    dependencies.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root_tag: str = ""
        self.stack: list[str] = []
        self.entries: list[dict[str, str]] = []
        self._current: dict[str, str] | None = None
        self._capture_key: str = ""
        self._capture_buf: list[str] = []
        self._element_count: int = 0
        self.unsafe_decl: bool = False

    @staticmethod
    def _local_name(tag: str) -> str:
        return tag.rsplit(":", 1)[-1].lower()

    def handle_decl(self, decl: str) -> None:
        lowered = decl.strip().lower()
        if lowered.startswith("doctype") or lowered.startswith("entity"):
            self.unsafe_decl = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._element_count += 1
        if self._element_count > MAX_FEED_ELEMENTS or len(self.stack) >= MAX_FEED_DEPTH:
            raise _FeedParseError("feed exceeds parser limits")
        local = self._local_name(tag)
        if not self.root_tag and not self.stack:
            self.root_tag = local
        parent = self.stack[-1] if self.stack else ""
        self.stack.append(local)

        if self.root_tag == "feed" and local == "entry" and parent == "feed":
            self._current = {}
            self._capture_key = ""
            self._capture_buf = []
        elif self.root_tag in ("rss", "rdf") and local == "item" and parent in ("channel", "rdf"):
            self._current = {}
            self._capture_key = ""
            self._capture_buf = []
        elif self._current is not None and parent in ("entry", "item") and not self._capture_key:
            if self.root_tag == "feed" and local == "link":
                if "link" not in self._current:
                    attr_map = {k.lower(): (v or "") for k, v in attrs}
                    href = attr_map.get("href", "").strip()
                    if href:
                        self._current["link"] = href
            elif local in ("id", "title", "updated", "published", "content", "summary", "link", "guid", "pubdate", "description"):
                self._capture_key = local
                self._capture_buf = []

    def handle_endtag(self, tag: str) -> None:
        local = self._local_name(tag)
        if not self.stack or self.stack[-1] != local:
            return
        self.stack.pop()
        if self._current is not None and self._capture_key == local and self.stack and self.stack[-1] in ("entry", "item"):
            if local not in self._current:
                self._current[local] = "".join(self._capture_buf)
            self._capture_key = ""
            self._capture_buf = []
        elif self._current is not None and (
            (self.root_tag == "feed" and local == "entry" and self.stack == ["feed"])
            or (self.root_tag in ("rss", "rdf") and local == "item" and self.stack in (["rss", "channel"], ["rdf"]))
        ):
            self.entries.append(self._current)
            self._current = None

    def handle_data(self, data: str) -> None:
        if self._capture_key:
            self._capture_buf.append(data)

    def unknown_decl(self, data: str) -> None:
        if data.startswith("CDATA[") and self._capture_key:
            self._capture_buf.append(data[6:])


def _parse_feed_xml(text: str) -> list[dict[str, Any]]:
    parser = _SafeFeedParser()
    try:
        parser.feed(text)
        parser.close()
    except _FeedParseError:
        return []
    if parser.unsafe_decl or not parser.entries:
        return []
    entries: list[dict[str, Any]] = []
    if parser.root_tag == "feed":
        for entry in parser.entries:
            entry_id = entry.get("id", "").strip()
            title = _strip_html(entry.get("title", ""))
            updated = (entry.get("updated") or entry.get("published") or "").strip()
            link = entry.get("link", "").strip()
            content = entry.get("content") or entry.get("summary") or ""
            plain = _strip_html(content)
            combined = f"{title} {plain}"
            entries.append(
                {
                    "id": entry_id,
                    "title": title,
                    "updated": updated,
                    "link": link,
                    "cves": _extract_cves(combined),
                    "bulletin_ids": sorted(set(GCP_BULLETIN_ID_PATTERN.findall(combined))),
                    "versions": sorted(set(GKE_VERSION_PATTERN.findall(combined))),
                    "severity": _extract_severity(combined),
                    "summary": truncate_text(plain, SUMMARY_EXCERPT_CHARS),
                }
            )
    elif parser.root_tag in ("rss", "rdf"):
        for item in parser.entries:
            title = _strip_html(item.get("title", ""))
            link = item.get("link", "").strip()
            guid = (item.get("guid") or link or title).strip()
            pub_date = item.get("pubdate", "").strip()
            desc = _strip_html(item.get("description", ""))
            combined = f"{title} {desc}"
            entries.append(
                {
                    "id": guid,
                    "title": title,
                    "updated": pub_date,
                    "link": link,
                    "cves": _extract_cves(combined),
                    "bulletin_ids": sorted(set(GCP_BULLETIN_ID_PATTERN.findall(combined))),
                    "versions": sorted(set(GKE_VERSION_PATTERN.findall(combined))),
                    "severity": _extract_severity(combined),
                    "summary": truncate_text(desc, SUMMARY_EXCERPT_CHARS),
                }
            )
    return entries


def parse_bulletins(raw_bytes: bytes) -> list[dict[str, Any]]:
    """Parse GKE Security Bulletins from JSON, Atom/RSS XML, or HTML."""
    text = raw_bytes.decode(UTF8_ENCODING, errors="replace").strip()
    if not text:
        return []
    if text.startswith(JSON_OBJECT_PREFIX) or text.startswith(JSON_ARRAY_PREFIX):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
        if isinstance(parsed, dict):
            for key in ("bulletins", "entries", "items"):
                if isinstance(parsed.get(key), list):
                    return [item for item in parsed[key] if isinstance(item, dict)]
            return [parsed]

    lowered_head = text[:SUMMARY_EXCERPT_CHARS].lower()
    if text.startswith("<") and not any(marker in text.lower() for marker in XML_UNSAFE_MARKERS):
        feed_entries = _parse_feed_xml(text)
        if feed_entries:
            return feed_entries

    # HTML fallback
    if "<" in lowered_head:
        results: list[dict[str, Any]] = []
        matches = list(HTML_HEADING_PATTERN.finditer(text))
        for idx, match in enumerate(matches):
            heading = _strip_html(match.group(2))
            start = match.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
            body_plain = _strip_html(text[start:end])
            combined = f"{heading} {body_plain}"
            cves = _extract_cves(combined)
            bids = sorted(set(GCP_BULLETIN_ID_PATTERN.findall(combined)))
            if cves or bids:
                results.append(
                    {
                        "id": bids[0] if bids else heading,
                        "title": heading,
                        "updated": "",
                        "link": "",
                        "cves": cves,
                        "bulletin_ids": bids,
                        "severity": _extract_severity(combined),
                        "summary": truncate_text(body_plain, SUMMARY_EXCERPT_CHARS),
                    }
                )
        if results:
            return results
        plain_all = _strip_html(text)
        cves_all = _extract_cves(plain_all)
        if cves_all:
            return [
                {
                    "id": cves_all[0],
                    "title": cves_all[0],
                    "updated": "",
                    "link": "",
                    "cves": cves_all,
                    "bulletin_ids": sorted(set(GCP_BULLETIN_ID_PATTERN.findall(plain_all))),
                    "severity": _extract_severity(plain_all),
                    "summary": truncate_text(plain_all, SUMMARY_EXCERPT_CHARS),
                }
            ]
    return []


def parse_openvex(raw_bytes: bytes) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse an OpenVEX JSON document into normalized statements and metadata."""
    try:
        doc = json.loads(raw_bytes.decode(UTF8_ENCODING))
    except (ValueError, UnicodeDecodeError) as exc:
        raise InvalidQueryError(f"Invalid OpenVEX JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise InvalidQueryError("OpenVEX document must be a JSON object")
    raw_statements = doc.get("statements")
    if not isinstance(raw_statements, list):
        raise InvalidQueryError("OpenVEX document must contain a 'statements' list")

    statements: list[dict[str, Any]] = []
    by_status: dict[str, int] = {}
    for stmt in raw_statements:
        if not isinstance(stmt, dict):
            continue
        vuln = stmt.get("vulnerability")
        if isinstance(vuln, dict):
            vuln_id = str(vuln.get("name") or vuln.get("@id") or "")
            vuln_aliases = [str(a) for a in vuln.get("aliases", []) if isinstance(a, str)]
            vuln_desc = str(vuln.get("description") or "")
        else:
            vuln_id = str(vuln or "")
            vuln_aliases = []
            vuln_desc = ""
        status = str(stmt.get("status") or "")
        if status:
            by_status[status] = by_status.get(status, 0) + 1
        products_out: list[str] = []
        for prod in stmt.get("products") or []:
            if isinstance(prod, dict):
                pid = str(prod.get("@id") or "")
                if pid:
                    products_out.append(pid)
                for sub in prod.get("subcomponents") or []:
                    if isinstance(sub, dict) and sub.get("@id"):
                        products_out.append(str(sub["@id"]))
            elif isinstance(prod, str):
                products_out.append(prod)
        statements.append(
            {
                "vulnerability": vuln_id,
                "aliases": vuln_aliases,
                "description": truncate_text(vuln_desc, SUMMARY_EXCERPT_CHARS),
                "status": status,
                "justification": str(stmt.get("justification") or ""),
                "impact_statement": str(stmt.get("impact_statement") or ""),
                "action_statement": str(stmt.get("action_statement") or ""),
                "products": products_out,
                "timestamp": str(stmt.get("timestamp") or doc.get("timestamp") or ""),
            }
        )
    metadata = {
        "document_id": str(doc.get("@id") or ""),
        "author": str(doc.get("author") or ""),
        "timestamp": str(doc.get("timestamp") or ""),
        "version": doc.get("version"),
        "by_status": by_status,
    }
    return statements, metadata


def _walk_tf_block(
    block: dict[str, Any],
    prefix: str,
    depth: int,
    attributes_out: list[dict[str, Any]],
    force_new_out: list[str],
) -> None:
    if depth > MAX_TF_DEPTH or not isinstance(block, dict):
        return
    attrs = block.get("attributes")
    if isinstance(attrs, dict):
        for name in sorted(attrs):
            spec = attrs[name]
            if not isinstance(spec, dict):
                continue
            full_path = f"{prefix}.{name}" if prefix else name
            desc = str(spec.get("description") or "")
            forces_new = bool(
                spec.get("force_new")
                or spec.get("requires_replace")
                or "forces a new resource" in desc.lower()
                or "changing this forces a new" in desc.lower()
            )
            if forces_new:
                force_new_out.append(full_path)
            attributes_out.append(
                {
                    "path": full_path,
                    "type": spec.get("type"),
                    "required": bool(spec.get("required", False)),
                    "optional": bool(spec.get("optional", False)),
                    "computed": bool(spec.get("computed", False)),
                    "deprecated": bool(spec.get("deprecated", False)),
                    "force_new": forces_new,
                }
            )
    block_types = block.get("block_types")
    if isinstance(block_types, dict):
        for name in sorted(block_types):
            nested = block_types[name]
            if not isinstance(nested, dict):
                continue
            child_block = nested.get("block")
            if isinstance(child_block, dict):
                child_prefix = f"{prefix}.{name}" if prefix else name
                _walk_tf_block(child_block, child_prefix, depth + 1, attributes_out, force_new_out)


def parse_tf_schema(raw_bytes: bytes, *, query: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse `terraform`/`tofu providers schema -json` and extract `force_new` attributes."""
    try:
        doc = json.loads(raw_bytes.decode(UTF8_ENCODING))
    except (ValueError, UnicodeDecodeError) as exc:
        raise InvalidQueryError(f"Invalid Terraform provider schema JSON: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("provider_schemas"), dict):
        raise InvalidQueryError("Expected JSON object with 'provider_schemas'")

    needle = (query or "").strip().lower()
    resources: list[dict[str, Any]] = []
    providers = sorted(doc["provider_schemas"])
    for provider_name in providers:
        provider_doc = doc["provider_schemas"][provider_name]
        if not isinstance(provider_doc, dict):
            continue
        res_schemas = provider_doc.get("resource_schemas")
        if not isinstance(res_schemas, dict):
            continue
        provider_matches = bool(needle and needle in provider_name.lower())
        for res_name in sorted(res_schemas):
            if needle and not provider_matches and needle not in res_name.lower():
                continue
            res_doc = res_schemas[res_name]
            if not isinstance(res_doc, dict):
                continue
            attrs: list[dict[str, Any]] = []
            force_new: list[str] = []
            _walk_tf_block(res_doc.get("block") or {}, "", 0, attrs, force_new)
            resources.append(
                {
                    "provider": provider_name,
                    "resource": res_name,
                    "version": res_doc.get("version"),
                    "force_new_attributes": sorted(set(force_new)),
                    "total_attributes": len(attrs),
                    "attributes": attrs,
                }
            )
    return resources, {"format_version": doc.get("format_version"), "providers": providers}


def _walk_openapi_schema(
    schema: dict[str, Any],
    prefix: str,
    depth: int,
    required_set: set[str],
    out: list[dict[str, Any]],
) -> None:
    if depth > MAX_CRD_DEPTH or len(out) >= MAX_CRD_FIELDS or not isinstance(schema, dict):
        return
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for prop_name in sorted(properties):
            if len(out) >= MAX_CRD_FIELDS:
                break
            prop = properties[prop_name]
            if not isinstance(prop, dict):
                continue
            path = f"{prefix}.{prop_name}" if prefix else prop_name
            validations = prop.get("x-kubernetes-validations") or []
            immutable = any(
                isinstance(rule, dict) and IMMUTABLE_CEL_MARKER in str(rule.get("rule", ""))
                for rule in validations
            )
            entry: dict[str, Any] = {
                "path": path,
                "type": prop.get("type", ""),
                "required": prop_name in required_set,
                "immutable": immutable,
                "description": truncate_text(str(prop.get("description") or ""), DESCRIPTION_EXCERPT_CHARS),
            }
            if "enum" in prop and isinstance(prop["enum"], list):
                entry["enum"] = prop["enum"]
            if "default" in prop:
                entry["default"] = prop["default"]
            out.append(entry)
            child_required = {str(r) for r in prop.get("required") or [] if isinstance(r, str)}
            if prop.get("type") == "array" and isinstance(prop.get("items"), dict):
                _walk_openapi_schema(prop["items"], f"{path}[]", depth + 1, set(), out)
            else:
                _walk_openapi_schema(prop, path, depth + 1, child_required, out)


def parse_crd_schema(raw_bytes: bytes) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse a Kubernetes CustomResourceDefinition JSON/YAML object into versioned OpenAPI fields."""
    text = raw_bytes.decode(UTF8_ENCODING, errors="replace")
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise InvalidQueryError(f"Invalid CRD JSON/YAML: {exc}") from exc
    if not isinstance(doc, dict):
        raise InvalidQueryError("CRD document must be a JSON or YAML object")
    metadata = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    spec = doc.get("spec") if isinstance(doc.get("spec"), dict) else {}
    versions_out: list[dict[str, Any]] = []
    for ver in spec.get("versions") or []:
        if not isinstance(ver, dict):
            continue
        openapi = (ver.get("schema") or {}).get("openAPIV3Schema") if isinstance(ver.get("schema"), dict) else {}
        fields: list[dict[str, Any]] = []
        root_required = {str(r) for r in (openapi or {}).get("required") or [] if isinstance(r, str)}
        _walk_openapi_schema(openapi or {}, "", 0, root_required, fields)
        versions_out.append(
            {
                "name": str(ver.get("name") or ""),
                "served": bool(ver.get("served", False)),
                "storage": bool(ver.get("storage", False)),
                "deprecated": bool(ver.get("deprecated", False)),
                "field_count": len(fields),
                "fields": fields,
            }
        )
    crd_meta = {
        "name": str(metadata.get("name") or ""),
        "group": str(spec.get("group") or ""),
        "scope": str(spec.get("scope") or ""),
        "names": spec.get("names") if isinstance(spec.get("names"), dict) else {},
    }
    return versions_out, crd_meta


def _matches_query(item: Any, needle: str) -> bool:
    if not needle:
        return True
    return needle in json.dumps(item, default=str).lower()


def _read_local_file(input_path: str, *, max_bytes: int = MAX_KNOWLEDGE_BYTES) -> bytes:
    path = Path(input_path)
    if not path.is_file():
        raise InvalidQueryError(f"Input file not found: {input_path}")
    try:
        if path.stat().st_size > max_bytes:
            raise InvalidQueryError(f"Input file exceeds {max_bytes} bytes")
    except OSError as exc:
        raise InvalidQueryError(f"Unable to read input file {input_path}: {exc}") from exc
    with path.open("rb") as handle:
        raw = handle.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise InvalidQueryError(f"Input file exceeds {max_bytes} bytes")
    return raw


def query_knowledge(
    *,
    kind: str,
    query: str | None = None,
    input_file: str | None = None,
    url: str | None = None,
    context: str | None = None,
    crd: str | None = None,
    cache_dir: str | None = None,
    cache_ttl: float = DEFAULT_CACHE_TTL_SECONDS,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    runner: CommandRunner = run_subprocess,
    session_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Read or fetch cached authoritative metadata for *kind*."""
    norm_kind = kind.strip().lower()
    if norm_kind not in SUPPORTED_KINDS:
        raise InvalidQueryError(f"Unsupported --kind {kind!r}; expected one of {SUPPORTED_KINDS}")
    if timeout_seconds <= 0:
        raise InvalidQueryError("--timeout must be > 0")

    needle = (query or "").strip().lower()
    cache = FileTTLCache(cache_dir, default_ttl_seconds=cache_ttl)
    receipts: list[dict[str, Any]] = []
    cached = False
    source_label = ""
    raw_bytes: bytes

    if input_file:
        max_local = MAX_LOCAL_SCHEMA_BYTES if norm_kind == KIND_TF_SCHEMA else MAX_KNOWLEDGE_BYTES
        raw_bytes = _read_local_file(input_file, max_bytes=max_local)
        source_label = str(input_file)
        receipts.append(
            CommandReceipt.capture(
                command=f"{LOCAL_FILE_RECEIPT_PREFIX}{shlex.quote(source_label)}",
                exit_code=EXIT_OK,
                output=raw_bytes,
                duration_ms=0,
            ).to_dict()
        )
        filter_needle = needle
    elif norm_kind == KIND_BULLETIN:
        target_url = validate_knowledge_url(url or DEFAULT_GKE_BULLETIN_FEED_URL)
        cache_key = cache.make_key(CACHE_NAMESPACE_KNOWLEDGE, {"kind": norm_kind, "url": target_url}) if cache.enabled else ""
        hit, hit_val = cache.get(cache_key) if cache_key else (False, None)
        if hit and isinstance(hit_val, dict) and isinstance(hit_val.get("text"), str):
            raw_bytes = hit_val["text"].encode(UTF8_ENCODING)
            source_label = str(hit_val.get("source", target_url))
            cached = True
        else:
            raw_bytes, final_url, receipt = _fetch_allowlisted_url(
                target_url, timeout_seconds=timeout_seconds, session_factory=session_factory
            )
            receipts.append(receipt.to_dict())
            source_label = final_url
            if cache_key:
                cache.set(cache_key, {"source": final_url, "text": raw_bytes.decode(UTF8_ENCODING, errors="replace")})
        filter_needle = needle
    elif norm_kind == KIND_OPENVEX:
        if not url:
            raise InvalidQueryError("knowledge --kind openvex requires --input <file> or an allowlisted --url")
        target_url = validate_knowledge_url(url)
        cache_key = cache.make_key(CACHE_NAMESPACE_KNOWLEDGE, {"kind": norm_kind, "url": target_url}) if cache.enabled else ""
        hit, hit_val = cache.get(cache_key) if cache_key else (False, None)
        if hit and isinstance(hit_val, dict) and isinstance(hit_val.get("text"), str):
            raw_bytes = hit_val["text"].encode(UTF8_ENCODING)
            source_label = str(hit_val.get("source", target_url))
            cached = True
        else:
            raw_bytes, final_url, receipt = _fetch_allowlisted_url(
                target_url, timeout_seconds=timeout_seconds, session_factory=session_factory
            )
            receipts.append(receipt.to_dict())
            source_label = final_url
            if cache_key:
                cache.set(cache_key, {"source": final_url, "text": raw_bytes.decode(UTF8_ENCODING, errors="replace")})
        filter_needle = needle
    elif norm_kind == KIND_TF_SCHEMA:
        raise InvalidQueryError("knowledge --kind tf-schema requires --input <providers-schema.json>")
    else:  # KIND_CRD_SCHEMA
        crd_name = (crd or query or "").strip()
        if not crd_name:
            raise InvalidQueryError("knowledge --kind crd-schema requires --input <file>, --crd <name>, or --query <name>")
        if not CRD_NAME_PATTERN.fullmatch(crd_name):
            raise InvalidQueryError(f"Invalid CRD name {crd_name!r}")
        filter_needle = needle if crd else ""
        argv = [KUBECTL_BIN]
        if context and context.strip():
            argv.append(f"--context={context.strip()}")
        argv.extend([KUBECTL_GET, f"{KUBECTL_CRD_PREFIX}{crd_name}", KUBECTL_OUTPUT_FLAG, KUBECTL_OUTPUT_JSON])
        cache_key = (
            cache.make_key(CACHE_NAMESPACE_KNOWLEDGE, {"kind": norm_kind, "crd": crd_name, "context": context or ""})
            if cache.enabled
            else ""
        )
        hit, hit_val = cache.get(cache_key) if cache_key else (False, None)
        if hit and isinstance(hit_val, dict) and isinstance(hit_val.get("text"), str):
            raw_bytes = hit_val["text"].encode(UTF8_ENCODING)
            source_label = str(hit_val.get("source", shlex.join(argv)))
            cached = True
        else:
            exit_code, stdout, stderr, duration_ms = runner(
                argv, min(timeout_seconds, DEFAULT_SUBPROCESS_TIMEOUT_SECONDS)
            )
            receipts.append(
                CommandReceipt.capture(
                    command=shlex.join(argv),
                    exit_code=exit_code,
                    output=stdout,
                    duration_ms=duration_ms,
                ).to_dict()
            )
            if exit_code != EXIT_OK:
                raise FleetQueryError(
                    f"Failed to read CRD {crd_name!r} (exit {exit_code}): "
                    f"{truncate_text(stderr.decode(UTF8_ENCODING, errors='replace'))}"
                )
            raw_bytes = stdout
            source_label = shlex.join(argv)
            if cache_key:
                cache.set(cache_key, {"source": source_label, "text": raw_bytes.decode(UTF8_ENCODING, errors="replace")})

    metadata: dict[str, Any] = {}
    if norm_kind == KIND_BULLETIN:
        items = [entry for entry in parse_bulletins(raw_bytes) if _matches_query(entry, filter_needle)]
    elif norm_kind == KIND_OPENVEX:
        statements, metadata = parse_openvex(raw_bytes)
        items = [stmt for stmt in statements if _matches_query(stmt, filter_needle)]
    elif norm_kind == KIND_TF_SCHEMA:
        items, metadata = parse_tf_schema(raw_bytes, query=filter_needle)
    else:
        versions, metadata = parse_crd_schema(raw_bytes)
        if filter_needle:
            items = [
                {
                    **ver,
                    "fields": [f for f in ver["fields"] if _matches_query(f, filter_needle)],
                }
                for ver in versions
            ]
        else:
            items = versions

    return {
        "schema": FLEET_QUERY_SCHEMA,
        "queried_at": utc_now_iso(),
        "resource": f"knowledge:{norm_kind}",
        "kind": norm_kind,
        "source": source_label,
        "cached": cached,
        "query": query or "",
        "count": len(items),
        "items": items,
        "metadata": metadata,
        "receipts": receipts,
        "receipt_bundle": receipt_bundle(receipts, skipped=int(cached)),
    }
