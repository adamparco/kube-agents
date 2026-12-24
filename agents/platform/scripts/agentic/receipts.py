"""Bounded Fleet Query -> outcome handoff. No file reads or execution authority.

The bundle checksum detects copy errors, not authorship. It is never a stdout
hash. Only the collector that saw the complete bytes supplies that field.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

# Bound the metadata even when a summary covers thousands of cluster reads.
MAX_SAMPLE = 8
MAX_BUNDLES = 32
MAX_OMITTED = (1 << 31) - 1
MAX_EXIT_CODE = 599  # Includes HTTP error statuses.
MIN_EXIT_CODE = -255
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
# Never relay CLI arguments, resource names, local files, URLs or page tokens.
OPERATIONS = {
    "kubectl": "Fleet Query: kubectl (arguments withheld)",
    "gcloud": "Fleet Query: gcloud (arguments withheld)",
    "GET": "Fleet Query: GET (URL withheld)",
    "POST": "Fleet Query: POST (URL withheld)",
}
RECEIPT_FIELDS = {"command", "exit_code", "timestamp", "stdout_sha256"}
BUNDLE_FIELDS = {"receipts", "omitted", "bundle_sha256"}


def _checksum(rows: list[dict[str, Any]], omitted: int) -> str:
    body = {"receipts": rows, "omitted": omitted}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def receipt_bundle(receipts: Sequence[dict[str, Any]], *, skipped: int = 0) -> dict[str, Any]:
    """Project only live reads, before rows or receipts are dropped for display."""
    rows = []
    for item in receipts[:MAX_SAMPLE]:
        operation = OPERATIONS.get(item["command"].partition(" ")[0])
        if operation:
            rows.append({
                "command": operation,
                "exit_code": item["exit_code"],
                "timestamp": item["timestamp"],
                "stdout_sha256": item["stdout_sha256"],
            })
    omitted = skipped + len(receipts) - len(rows)
    return {"receipts": rows, "omitted": omitted, "bundle_sha256": _checksum(rows, omitted)}


def _intact(bundle: Any) -> bool:
    if not isinstance(bundle, dict) or bundle.keys() != BUNDLE_FIELDS:
        return False
    rows, omitted = bundle["receipts"], bundle["omitted"]
    if not isinstance(rows, list) or len(rows) > MAX_SAMPLE:
        return False
    if type(omitted) is not int or not 0 <= omitted <= MAX_OMITTED:
        return False
    for row in rows:
        if not isinstance(row, dict) or row.keys() != RECEIPT_FIELDS or row["command"] not in OPERATIONS.values():
            return False
        code, digest, stamp = row["exit_code"], row["stdout_sha256"], row["timestamp"]
        if type(code) is not int or not MIN_EXIT_CODE <= code <= MAX_EXIT_CODE:
            return False
        if not isinstance(digest, str) or (digest and (code != 0 or not HEX_DIGEST.fullmatch(digest))):
            return False
        try:
            if datetime.strptime(stamp, TIMESTAMP_FORMAT).strftime(TIMESTAMP_FORMAT) != stamp:
                return False
        except (TypeError, ValueError):
            return False
    return bundle["bundle_sha256"] == _checksum(rows, omitted)


def expand_receipt_bundles(outcome: dict[str, Any]) -> dict[str, Any]:
    """Append supplied evidence, never match or fill in caller-authored receipts."""
    if "receipt_bundles" not in outcome:
        return outcome
    result = dict(outcome)
    bundles = result.pop("receipt_bundles")
    if not isinstance(bundles, list) or len(bundles) > MAX_BUNDLES:
        raise ValueError(f"receipt_bundles must be a list of at most {MAX_BUNDLES} items")
    rows = []
    invalid = omitted = 0
    for bundle in bundles:
        if not _intact(bundle):
            invalid += 1
            continue
        rows.extend(bundle["receipts"])
        omitted += bundle["omitted"]
    if rows:
        existing = result.get("command_receipts", [])
        if not isinstance(existing, list):
            raise ValueError("command_receipts must be a list")
        result["command_receipts"] = existing + rows
    if omitted or invalid:
        # The store must merge prior links before adding any gap note.
        result["receipt_gaps"] = {"omitted": omitted, "invalid": invalid}
    return result
