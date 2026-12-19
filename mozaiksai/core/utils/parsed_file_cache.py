"""Parse a declarative file once per on-disk version and share the result.

Request paths read app contracts on every call: each module action resolves its
data aliases from ``app/data/contract.json`` and each database handle resolves
``MONGO_URI`` through ``app/security/secrets.yaml``. Re-parsing them every time
put seconds of synchronous work on the event loop for a large app.
``ParsedFileCache`` keeps one parsed value per resolved path instead.

Freshness. Every load stats the file and compares its modification time, size
and file id with the cached entry, so an edit, a replacement or a deletion is
seen on the next call. A file modified within ``RACY_WINDOW_NS`` of the moment
it is read is parsed but not cached: a second write inside the filesystem's
timestamp granularity could keep the same modification time and size, so such
a file is re-read on every call until it settles.

Sharing. Every caller receives the same cached value, so parse functions build
it with ``freeze_json``. ``ReadOnlyDict`` and ``ReadOnlyList`` keep existing
``isinstance(value, dict)`` and ``isinstance(value, list)`` guards working and
raise ``TypeError`` on mutation; ``copy.deepcopy`` returns a plain mutable copy.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Generic, NoReturn, TypeVar

T = TypeVar("T")

RACY_WINDOW_NS = 2_000_000_000
"""Files modified this recently are re-read: covers 2 s FAT and 1 s HFS+ timestamps."""

_MAX_ENTRIES = 16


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


class ParsedFileCache(Generic[T]):
    """One parsed value per resolved path, re-parsed when the file changes."""

    def __init__(self, parse: Callable[[Path], T], *, max_entries: int = _MAX_ENTRIES) -> None:
        self._parse = parse
        self._max_entries = max_entries
        self._entries: dict[Path, tuple[tuple[int, int, int], T]] = {}
        # Held across the parse so concurrent first loads parse the file once.
        # The parse never awaits and never re-enters this cache.
        self._lock = threading.Lock()

    def load(self, path: Path) -> T:
        """Return the parsed file, parsing it only when it changed on disk.

        Raises what ``path.stat()`` or the parse function raises, as an
        uncached read would. A failed parse is never cached.
        """
        with self._lock:
            try:
                stat = path.stat()
            except OSError:
                self._entries.pop(path, None)
                raise
            version = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
            cached = self._entries.get(path)
            if cached is not None and cached[0] == version:
                return cached[1]
            self._entries.pop(path, None)
            value = self._parse(path)
            if time.time_ns() - stat.st_mtime_ns >= RACY_WINDOW_NS:
                if len(self._entries) >= self._max_entries:
                    del self._entries[next(iter(self._entries))]
                self._entries[path] = (version, value)
            return value

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


__all__ = [
    "RACY_WINDOW_NS",
    "ParsedFileCache",
    "ReadOnlyDict",
    "ReadOnlyList",
    "freeze_json",
    "thaw_json",
]
