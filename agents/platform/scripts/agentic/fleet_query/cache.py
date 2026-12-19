"""Atomic TTL file cache keyed by SHA-256 of canonical request payloads."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import UTF8_ENCODING, canonical_json, sha256_hex

DEFAULT_CACHE_TTL_SECONDS = 300.0
CACHE_ENTRY_SUFFIX = ".json"
CACHE_TEMP_PREFIX = ".fleet-query-cache-"
CACHE_TEMP_SUFFIX = ".tmp"
CACHE_KEY_PATTERN = re.compile(r"^[0-9a-f]{64}\Z")
CACHE_ENTRY_VERSION = 1
FIELD_VERSION = "v"
FIELD_STORED_AT = "stored_at"
FIELD_VALUE = "value"


class FileTTLCache:
    """Content-keyed JSON file cache using atomic rename writes and TTL expiration."""

    def __init__(
        self,
        cache_dir: str | Path | None,
        *,
        default_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._dir = Path(cache_dir) if cache_dir else None
        self._default_ttl = float(default_ttl_seconds)
        self._clock = clock

    @property
    def enabled(self) -> bool:
        return self._dir is not None and self._default_ttl > 0

    @staticmethod
    def make_key(namespace: str, payload: Any) -> str:
        """Compute a deterministic SHA-256 cache key for *namespace* and *payload*."""
        encoded = canonical_json({"namespace": namespace, "payload": payload}).encode(UTF8_ENCODING)
        return sha256_hex(encoded)

    def _entry_path(self, key: str) -> Path | None:
        if self._dir is None or not CACHE_KEY_PATTERN.fullmatch(key):
            return None
        return self._dir / f"{key}{CACHE_ENTRY_SUFFIX}"

    def get(self, key: str, *, ttl_seconds: float | None = None) -> tuple[bool, Any]:
        """Return `(True, value)` when *key* exists and has not expired, else `(False, None)`."""
        effective_ttl = self._default_ttl if ttl_seconds is None else float(ttl_seconds)
        if effective_ttl <= 0:
            return False, None
        path = self._entry_path(key)
        if path is None or not path.is_file():
            return False, None
        try:
            raw = json.loads(path.read_text(encoding=UTF8_ENCODING))
        except (OSError, ValueError, UnicodeDecodeError):
            return False, None
        if not isinstance(raw, dict) or raw.get(FIELD_VERSION) != CACHE_ENTRY_VERSION:
            return False, None
        stored_at = raw.get(FIELD_STORED_AT)
        if not isinstance(stored_at, (int, float)) or isinstance(stored_at, bool):
            return False, None
        if self._clock() - float(stored_at) > effective_ttl:
            return False, None
        return True, raw.get(FIELD_VALUE)

    def set(self, key: str, value: Any, *, ttl_seconds: float | None = None) -> None:
        """Atomically persist *value* under *key* when caching is enabled."""
        effective_ttl = self._default_ttl if ttl_seconds is None else float(ttl_seconds)
        if effective_ttl <= 0:
            return
        path = self._entry_path(key)
        if path is None or self._dir is None:
            return
        self._dir.mkdir(parents=True, exist_ok=True)
        envelope = {
            FIELD_VERSION: CACHE_ENTRY_VERSION,
            FIELD_STORED_AT: float(self._clock()),
            FIELD_VALUE: value,
        }
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=str(self._dir),
                prefix=CACHE_TEMP_PREFIX,
                suffix=CACHE_TEMP_SUFFIX,
            )
            with os.fdopen(fd, "w", encoding=UTF8_ENCODING) as handle:
                json.dump(envelope, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
