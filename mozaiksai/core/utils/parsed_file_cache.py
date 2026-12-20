"""Parse a declarative file once per on-disk version and share the result.

Request paths read app contracts on every call: each module action resolves its
data aliases from ``app/data/contract.json`` and each database handle resolves
``MONGO_URI`` through ``app/security/secrets.yaml``. Re-parsing them every time
put seconds of synchronous work on the event loop for a large app.
``ParsedFileCache`` keeps one parsed value per resolved path instead.

Freshness. Every load stats the file and compares a signature with the cached
entry: modification time, size and file id, plus the change time on POSIX,
where a process cannot set it. An edit, a replacement or a deletion is
therefore seen on the next call. Two rules close the remaining gaps:

- A value is cached only when the file's last change (modification time, and
  on POSIX also change time) was already ``RACY_WINDOW_NS`` old at the stat
  taken before the read, and a second stat after the parse matches the first.
  Two writes inside one filesystem timestamp tick can share every timestamp
  and size, so a recently changed file is re-read and re-hashed on every call
  until it settles, and a file that changes while it is being read is never
  published.
- Guarantee: a returned value was read no more than ``REVALIDATE_INTERVAL_S``
  (5 s) before the call's last filesystem check. The only exception is the
  uncached fallback when every attempt exceeds that.

  Every return or publish decision uses a monotonic clock reading taken after
  the call's last stat: on a cache hit, after the stat that validated the
  entry; on a miss, after the stat that confirms the file did not change
  while it was read and parsed. A slow or stalled read, parse or stat
  therefore cannot hand out bytes older than the bound. A load that misses it
  reads again, up to ``_MAX_READ_ATTEMPTS`` times, reusing the parse when the
  bytes match; if every attempt misses it, the load returns its last read, the
  freshest available, without caching it. A trusted entry is re-read and its
  content hash compared once its bytes reach that age, and re-parsed only if
  they differ. This bounds the one change a signature cannot see: a same-size
  rewrite that puts back the previous modification time, on a platform
  without a change time (Windows).

Locking. Each resolved path has its own lock, so concurrent first loads of a
file parse it once while a slow or stalled file never blocks readers of
another. A small state lock guards the entry table and the lock registry and
is never held across filesystem access or parsing.

Sharing. Every caller receives the same cached value, so parse functions build
it with ``freeze_json``. ``ReadOnlyDict`` and ``ReadOnlyList`` keep existing
``isinstance(value, dict)`` and ``isinstance(value, list)`` guards working and
raise ``TypeError`` on mutation. ``copy.deepcopy`` and ``pickle`` return plain
mutable copies, and JSON and YAML dump them as plain mappings and sequences.
"""
from __future__ import annotations

import hashlib
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time_ns
from typing import Any, Generic, NoReturn, TypeVar

import yaml
from yaml.representer import SafeRepresenter

T = TypeVar("T")

RACY_WINDOW_NS = 2_000_000_000
"""Files modified this recently are re-read: covers 2 s FAT and 1 s HFS+ timestamps."""

REVALIDATE_INTERVAL_S = 5.0
"""Most a returned value's read may precede the call's last filesystem check, in seconds."""

_MAX_READ_ATTEMPTS = 3
"""Reads one load makes before returning bytes older than the interval, uncached."""

_MAX_ENTRIES = 16
_POSIX_CHANGE_TIME = os.name == "posix"


def _refuse_mutation(self: Any, *args: Any, **kwargs: Any) -> NoReturn:
    raise TypeError(
        f"{type(self).__name__} is a shared read-only view of a cached file; "
        "use copy.deepcopy() for a mutable copy"
    )


class ReadOnlyDict(dict[Any, Any]):
    """A ``dict`` that refuses mutation, so one parsed value can be shared."""

    __slots__ = ()
    __setitem__ = __delitem__ = __ior__ = _refuse_mutation
    clear = pop = popitem = setdefault = update = _refuse_mutation

    def __copy__(self) -> dict[Any, Any]:
        return dict(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> Any:
        return thaw_json(self)

    def __reduce__(self) -> tuple[Any, ...]:
        return (dict, (thaw_json(self),))


class ReadOnlyList(list[Any]):
    """A ``list`` that refuses mutation, so one parsed value can be shared."""

    __slots__ = ()
    __setitem__ = __delitem__ = __iadd__ = __imul__ = _refuse_mutation
    append = clear = extend = insert = pop = remove = reverse = sort = _refuse_mutation

    def __copy__(self) -> list[Any]:
        return list(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> Any:
        return thaw_json(self)

    def __reduce__(self) -> tuple[Any, ...]:
        return (list, (thaw_json(self),))


# YAML representers match exact types first, then walk the MRO through
# multi-representers, where the full Dumper would emit a python/object tag.
for _dumper in (yaml.SafeDumper, yaml.Dumper, getattr(yaml, "CSafeDumper", None), getattr(yaml, "CDumper", None)):
    if _dumper is not None:
        _dumper.add_multi_representer(ReadOnlyDict, SafeRepresenter.represent_dict)
        _dumper.add_multi_representer(ReadOnlyList, SafeRepresenter.represent_list)


def freeze_json(value: Any) -> Any:
    """Return parsed JSON/YAML data with every dict and list made read-only."""
    if isinstance(value, dict):
        return ReadOnlyDict({key: freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return ReadOnlyList([freeze_json(item) for item in value])
    return value


def thaw_json(value: Any) -> Any:
    """Return a plain, mutable deep copy of dict/list data."""
    if isinstance(value, dict):
        return {key: thaw_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [thaw_json(item) for item in value]
    return value


def _stat(path: Path) -> os.stat_result:
    """The cache's one way to stat a file, so tests can delay or observe it."""
    return path.stat()


def _signature(stat: os.stat_result) -> tuple[int, ...]:
    if _POSIX_CHANGE_TIME:
        return (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
    # Windows st_ctime is the creation time, which a rewrite does not change.
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def _last_change_ns(stat: os.stat_result) -> int:
    # A timestamp is only a change detector once a later write would land in a
    # later tick of it, so the newest one decides when the file has settled.
    if _POSIX_CHANGE_TIME:
        return max(stat.st_mtime_ns, stat.st_ctime_ns)
    return stat.st_mtime_ns


def _fresh(read_at: float, checked: float) -> bool:
    """Whether bytes read at ``read_at`` are inside the bound at ``checked``.

    ``checked`` must be a monotonic reading taken after the call's last
    filesystem access, so a stalled stat or read counts against the bytes.
    """
    return checked - read_at < REVALIDATE_INTERVAL_S


@dataclass(frozen=True)
class _Entry:
    signature: tuple[int, ...]
    digest: bytes
    value: Any
    # Monotonic time taken just before the read that produced ``digest``. Its
    # age is always measured against a reading taken after the latest stat.
    read_at: float
    # False: the bytes may still change unseen, so every load re-reads them.
    trusted: bool


class _PathLock:
    """One path's lock and how many loads hold or wait for it."""

    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.users = 0


class ParsedFileCache(Generic[T]):
    """One parsed value per resolved path, re-parsed when the file's bytes change."""

    def __init__(self, parse: Callable[[bytes], T], *, max_entries: int = _MAX_ENTRIES) -> None:
        self._parse = parse
        self._max_entries = max_entries
        self._entries: dict[Path, _Entry] = {}
        self._path_locks: dict[Path, _PathLock] = {}
        # Guards _entries and _path_locks only; never held across filesystem
        # access or parsing. The parse never awaits and never re-enters.
        self._state = threading.Lock()

    def load(self, path: Path) -> T:
        """Return the parsed file, parsing it only when its bytes changed.

        Raises what the stat, the read or the parse function raises, as an
        uncached read would. A failed parse is never cached.
        """
        with self._path_lock(path):
            return self._load(path)

    def clear(self) -> None:
        with self._state:
            self._entries.clear()

    @contextmanager
    def _path_lock(self, path: Path) -> Iterator[None]:
        key = path
        with self._state:
            slot = self._path_locks.get(key)
            if slot is None:
                slot = self._path_locks[key] = _PathLock()
            slot.users += 1
        try:
            with slot.lock:
                yield
        finally:
            with self._state:
                slot.users -= 1
                if slot.users == 0 and self._path_locks.get(key) is slot:
                    del self._path_locks[key]

    def _load(self, path: Path) -> T:
        entry = self._entry(path)
        # (digest, value) of the newest bytes seen, so a retry or an unchanged
        # revalidation reuses the parse instead of repeating it.
        known = (entry.digest, entry.value) if entry is not None else None
        value: Any = None
        for _attempt in range(_MAX_READ_ATTEMPTS):
            checked_at = time_ns()
            try:
                stat = _stat(path)
                after_stat = monotonic()
                signature = _signature(stat)
                entry = self._entry(path)
                if (
                    entry is not None
                    and entry.trusted
                    and entry.signature == signature
                    and _fresh(entry.read_at, after_stat)
                ):
                    return entry.value  # type: ignore[no-any-return]
                read_at = monotonic()
                raw = path.read_bytes()
            except OSError:
                self._drop(path)
                raise
            digest = hashlib.sha256(raw).digest()
            if known is not None and known[0] == digest:
                value = known[1]
            else:
                try:
                    value = self._parse(raw)
                except BaseException:
                    self._drop(path)
                    raise
            known = (digest, value)
            unchanged = self._unchanged(path, signature)
            if not _fresh(read_at, monotonic()):
                # The read, parse or confirming stat ran past the bound, so
                # these bytes may be stale already. Read again.
                continue
            trusted = unchanged and checked_at - _last_change_ns(stat) >= RACY_WINDOW_NS
            self._publish(path, _Entry(signature, digest, value, read_at=read_at, trusted=trusted))
            return value  # type: ignore[no-any-return]
        # Every attempt ran past the bound: the last read is the freshest
        # there is. Return it without caching it.
        return value  # type: ignore[no-any-return]

    @staticmethod
    def _unchanged(path: Path, signature: tuple[int, ...]) -> bool:
        try:
            return _signature(_stat(path)) == signature
        except OSError:
            return False

    def _entry(self, path: Path) -> _Entry | None:
        with self._state:
            return self._entries.get(path)

    def _drop(self, path: Path) -> None:
        with self._state:
            self._entries.pop(path, None)

    def _publish(self, path: Path, entry: _Entry) -> None:
        with self._state:
            current = self._entries.get(path)
            if current is not None and current.read_at > entry.read_at:
                # A snapshot read later is already published; an older read
                # must not replace it. Loads of one path hold its lock, so this
                # guards against a future change that lets them overlap.
                return
            self._entries.pop(path, None)
            if len(self._entries) >= self._max_entries:
                del self._entries[next(iter(self._entries))]
            self._entries[path] = entry


__all__ = [
    "RACY_WINDOW_NS",
    "REVALIDATE_INTERVAL_S",
    "ParsedFileCache",
    "ReadOnlyDict",
    "ReadOnlyList",
    "freeze_json",
    "thaw_json",
]
