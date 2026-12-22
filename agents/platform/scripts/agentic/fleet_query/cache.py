"""Atomic TTL file cache keyed by SHA-256 of canonical request payloads."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import UTF8_ENCODING, canonical_json, sha256_hex

DEFAULT_CACHE_TTL_SECONDS = 300.0
DEFAULT_MAX_ENTRIES = 10_000
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
DEFAULT_PRUNE_INTERVAL_WRITES = 64
DEFAULT_PRUNE_INTERVAL_SECONDS = 60.0
SHARD_PREFIX_LEN = 2
SHARD_DIR_PATTERN = re.compile(r"^[0-9a-f]{2}\Z")
HEADER_PEEK_BYTES = 256
STORED_AT_RE = re.compile(rb'"stored_at"\s*:\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)')
TTL_RE = re.compile(rb'"ttl"\s*:\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)')
CACHE_ENTRY_SUFFIX = ".json"
CACHE_TEMP_PREFIX = ".fleet-query-cache-"
CACHE_TEMP_SUFFIX = ".tmp"
CACHE_KEY_PATTERN = re.compile(r"^[0-9a-f]{64}\Z")
CACHE_ENTRY_VERSION = 1
FIELD_VERSION = "v"
FIELD_STORED_AT = "stored_at"
FIELD_TTL = "ttl"
FIELD_VALUE = "value"


def _peek_entry_timing(path: str, default_ttl: float) -> tuple[float | None, float]:
    """Read `(stored_at, ttl)` cheaply from the envelope header without parsing huge values."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(HEADER_PEEK_BYTES)
    except OSError:
        return None, default_ttl
    stored_match = STORED_AT_RE.search(head)
    if stored_match is not None:
        try:
            stored_at = float(stored_match.group(1))
        except ValueError:
            stored_at = None
        ttl_match = TTL_RE.search(head)
        ttl_val = default_ttl
        if ttl_match is not None:
            try:
                parsed_ttl = float(ttl_match.group(1))
                if parsed_ttl > 0:
                    ttl_val = parsed_ttl
            except ValueError:
                pass
        if stored_at is not None:
            return stored_at, ttl_val
    try:
        with open(path, "r", encoding=UTF8_ENCODING) as handle:
            raw = json.load(handle)
    except (OSError, ValueError, UnicodeDecodeError):
        return None, default_ttl
    if not isinstance(raw, dict):
        return None, default_ttl
    stored_raw = raw.get(FIELD_STORED_AT)
    if not isinstance(stored_raw, (int, float)) or isinstance(stored_raw, bool):
        return None, default_ttl
    ttl_raw = raw.get(FIELD_TTL)
    ttl_val = float(ttl_raw) if isinstance(ttl_raw, (int, float)) and not isinstance(ttl_raw, bool) and ttl_raw > 0 else default_ttl
    return float(stored_raw), ttl_val


class FileTTLCache:
    """Content-keyed JSON file cache using atomic rename writes, sharding, and bounded TTL eviction."""

    def __init__(
        self,
        cache_dir: str | Path | None,
        *,
        default_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        fsync: bool = False,
        sharded: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._dir = Path(cache_dir) if cache_dir else None
        self._default_ttl = float(default_ttl_seconds)
        self._max_entries = int(max_entries)
        self._max_bytes = int(max_bytes)
        self._fsync = bool(fsync)
        self._sharded = bool(sharded)
        self._clock = clock
        self._lock = threading.Lock()
        self._writes_since_prune = 0
        self._last_prune_at: float | None = None

    @property
    def enabled(self) -> bool:
        return self._dir is not None and self._default_ttl > 0

    @staticmethod
    def make_key(namespace: str, payload: Any) -> str:
        """Compute a deterministic SHA-256 cache key for *namespace* and *payload*."""
        encoded = canonical_json({"namespace": namespace, "payload": payload}).encode(UTF8_ENCODING)
        return sha256_hex(encoded)

    def _flat_path(self, key: str) -> Path | None:
        if self._dir is None or not CACHE_KEY_PATTERN.fullmatch(key):
            return None
        return self._dir / f"{key}{CACHE_ENTRY_SUFFIX}"

    def _sharded_path(self, key: str) -> Path | None:
        if self._dir is None or not CACHE_KEY_PATTERN.fullmatch(key):
            return None
        return self._dir / key[:SHARD_PREFIX_LEN] / f"{key}{CACHE_ENTRY_SUFFIX}"

    def _entry_path(self, key: str) -> Path | None:
        if self._sharded:
            return self._sharded_path(key)
        return self._flat_path(key)

    def _candidate_paths(self, key: str) -> tuple[Path, ...]:
        if self._dir is None or not CACHE_KEY_PATTERN.fullmatch(key):
            return ()
        sharded = self._dir / key[:SHARD_PREFIX_LEN] / f"{key}{CACHE_ENTRY_SUFFIX}"
        flat = self._dir / f"{key}{CACHE_ENTRY_SUFFIX}"
        if self._sharded:
            return (sharded, flat)
        return (flat, sharded)

    def get(self, key: str, *, ttl_seconds: float | None = None) -> tuple[bool, Any]:
        """Return `(True, value)` when *key* exists and has not expired, else `(False, None)`."""
        effective_ttl = self._default_ttl if ttl_seconds is None else float(ttl_seconds)
        if effective_ttl <= 0:
            return False, None
        path: Path | None = None
        for candidate in self._candidate_paths(key):
            if candidate.is_file():
                path = candidate
                break
        if path is None:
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

    def _iter_entry_stats(self) -> tuple[list[tuple[str, int, float]], list[str]]:
        if self._dir is None:
            return [], []
        entries: list[tuple[str, int, float]] = []
        shard_dirs: list[str] = []
        try:
            top_iter = os.scandir(self._dir)
        except OSError:
            return [], []
        suffix_len = len(CACHE_ENTRY_SUFFIX)
        with top_iter:
            for item in top_iter:
                name = item.name
                try:
                    if item.is_file(follow_symlinks=False):
                        if name.endswith(CACHE_ENTRY_SUFFIX) and CACHE_KEY_PATTERN.fullmatch(name[:-suffix_len]):
                            st = item.stat(follow_symlinks=False)
                            entries.append((item.path, st.st_size, st.st_mtime))
                    elif item.is_dir(follow_symlinks=False) and SHARD_DIR_PATTERN.fullmatch(name):
                        shard_dirs.append(item.path)
                        with os.scandir(item.path) as sub_iter:
                            for sub in sub_iter:
                                sname = sub.name
                                if (
                                    sub.is_file(follow_symlinks=False)
                                    and sname.endswith(CACHE_ENTRY_SUFFIX)
                                    and CACHE_KEY_PATTERN.fullmatch(sname[:-suffix_len])
                                ):
                                    st = sub.stat(follow_symlinks=False)
                                    entries.append((sub.path, st.st_size, st.st_mtime))
                except OSError:
                    continue
        return entries, shard_dirs

    def prune(self) -> int:
        """Evict expired cache entries first, then oldest `mtime` until within entry and byte limits."""
        with self._lock:
            now = float(self._clock())
            self._writes_since_prune = 0
            self._last_prune_at = now
            if self._dir is None or not self._dir.is_dir():
                return 0
            raw_entries, shard_dirs = self._iter_entry_stats()
            removed = 0
            remaining: list[tuple[float, float, str, int]] = []
            total_bytes = 0
            for path, size, mtime in raw_entries:
                stored_at, entry_ttl = _peek_entry_timing(path, self._default_ttl)
                if stored_at is not None and entry_ttl > 0 and now - stored_at > entry_ttl:
                    try:
                        os.unlink(path)
                        removed += 1
                    except OSError:
                        pass
                    continue
                remaining.append((mtime, stored_at if stored_at is not None else mtime, path, size))
                total_bytes += size

            over_entries = self._max_entries > 0 and len(remaining) > self._max_entries
            over_bytes = self._max_bytes > 0 and total_bytes > self._max_bytes
            if over_entries or over_bytes:
                remaining.sort(key=lambda item: (item[0], item[1], item[2]))
                kept = len(remaining)
                for _mtime, _stored, path, size in remaining:
                    need_entries = self._max_entries > 0 and kept > self._max_entries
                    need_bytes = self._max_bytes > 0 and total_bytes > self._max_bytes
                    if not (need_entries or need_bytes):
                        break
                    try:
                        os.unlink(path)
                        removed += 1
                    except OSError:
                        pass
                    kept -= 1
                    total_bytes -= size

            if removed:
                for shard_dir in shard_dirs:
                    try:
                        os.rmdir(shard_dir)
                    except OSError:
                        pass
            return removed

    def set(self, key: str, value: Any, *, ttl_seconds: float | None = None) -> None:
        """Atomically persist *value* under *key* when caching is enabled."""
        effective_ttl = self._default_ttl if ttl_seconds is None else float(ttl_seconds)
        if effective_ttl <= 0:
            return
        path = self._entry_path(key)
        if path is None or self._dir is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        now = float(self._clock())
        envelope = {
            FIELD_VERSION: CACHE_ENTRY_VERSION,
            FIELD_STORED_AT: now,
            FIELD_TTL: effective_ttl,
            FIELD_VALUE: value,
        }
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=str(path.parent),
                prefix=CACHE_TEMP_PREFIX,
                suffix=CACHE_TEMP_SUFFIX,
            )
            with os.fdopen(fd, "w", encoding=UTF8_ENCODING) as handle:
                json.dump(envelope, handle)
                if self._fsync:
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

        alt_path = self._flat_path(key) if self._sharded else self._sharded_path(key)
        if alt_path is not None and alt_path != path and alt_path.is_file():
            try:
                os.unlink(alt_path)
            except OSError:
                pass

        should_prune = False
        with self._lock:
            self._writes_since_prune += 1
            write_threshold = DEFAULT_PRUNE_INTERVAL_WRITES
            if self._max_entries > 0:
                write_threshold = max(1, min(write_threshold, self._max_entries))
            if self._writes_since_prune >= write_threshold:
                should_prune = True
            elif self._last_prune_at is not None and now - self._last_prune_at >= DEFAULT_PRUNE_INTERVAL_SECONDS:
                should_prune = True
        if should_prune:
            self.prune()
