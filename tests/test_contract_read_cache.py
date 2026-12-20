"""The app data contract and secret contract are parsed once per on-disk version.

Module actions resolve data aliases and database handles many times per call.
Re-reading ``app/data/contract.json`` (639 KB in App Zero) and
``app/security/secrets.yaml`` on each of those put seconds of synchronous work
on the event loop. These tests pin the cache: one read per file version, edits
still seen, shared values that callers cannot corrupt, and concurrent callers
that share one parse.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import pickle
import statistics
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import yaml

from mozaiksai.core.core_config import close_mongo_client, get_mongo_client
from mozaiksai.core.runtime.persistence import app_data
from mozaiksai.core.runtime.persistence.app_data import (
    DATA_COLLECTIONS,
    aliases_from_data_contract,
    app_data_from_context,
    collection_name_for_alias,
    default_data_contract_path,
    known_data_aliases,
    load_app_data_contract,
)
from mozaiksai.core.runtime.persistence.indexes import _iter_indexed_collections
from mozaiksai.core.secrets import (
    SecretContractError,
    app_secrets,
    inspect_secret_config,
    load_secret_contract,
    resolve_secret,
    validate_secret_contract,
)
from mozaiksai.core.utils import parsed_file_cache

SECRETS = {
    "version": 1,
    "provider": {"type": "env"},
    "secrets": [{"env": "MONGO_URI", "required": True}, {"env": "SERVICE_KEY"}],
}


def _contract(aliases: dict[str, str]) -> dict[str, Any]:
    return {"aliases": [{"alias": key, "collection": value} for key, value in aliases.items()]}


def _synthetic_contract(target_bytes: int = 640_000) -> dict[str, Any]:
    """A data contract the size of App Zero's, built from module surfaces."""
    surfaces: list[dict[str, Any]] = []
    while len(json.dumps({"surfaces": surfaces})) < target_bytes:
        index = len(surfaces)
        surfaces.append({
            "surface_id": f"module_{index}",
            "surface_kind": "module",
            "collections": [
                {
                    "name": f"entity_{column}",
                    "data_alias": f"module_{index}.entity_{column}",
                    "mongo_collection": f"module_{index}_entity_{column}",
                    "fields": [
                        {"name": f"field_{field}", "type": "string", "required": field % 2 == 0,
                         "description": "Synthetic field that sizes the contract like a large app."}
                        for field in range(8)
                    ],
                    "indexes": [{"name": f"entity_{column}_scope", "keys": [{"field": "field_0", "order": 1}]}],
                }
                for column in range(6)
            ],
        })
    return {"surfaces": surfaces}


def _age(path: Path, *, seconds_ago: int = 3600) -> None:
    """Give a file the timestamp of one written long ago, as a deployed app's is."""
    stamp = time.time_ns() - seconds_ago * 1_000_000_000
    os.utime(path, ns=(stamp, stamp))


def _write(path: Path, text: str, *, seconds_ago: int | None = 3600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if seconds_ago is not None:
        _age(path, seconds_ago=seconds_ago)
    return path


def _workspace(root: Path, contract: dict[str, Any], secrets: dict[str, Any] | None = SECRETS) -> Path:
    app = root / "app"
    _write(app / "app.json", '{"app_id": "cache-test"}')
    _write(app / "data" / "contract.json", json.dumps(contract))
    if secrets is not None:
        _write(app / "security" / "secrets.yaml", json.dumps(secrets))
    return app


class _Clock:
    """The cache's clocks, moved only when a test says so.

    By default loads happen an hour after the files were written, as a deployed
    app's are: POSIX change times cannot be backdated, and a file changed
    within the racy window is deliberately never trusted. Tests of that window
    set ``wall_ns`` themselves.
    """

    def __init__(self) -> None:
        self.monotonic_s = 1_000.0
        self.wall_ns: int | None = None

    def monotonic(self) -> float:
        return self.monotonic_s

    def time_ns(self) -> int:
        return self.wall_ns if self.wall_ns is not None else time.time_ns() + 3_600_000_000_000

    def advance_past_revalidation(self) -> None:
        self.monotonic_s += parsed_file_cache.REVALIDATE_INTERVAL_S + 0.001


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> _Clock:
    for name in ("PLATFORM_PATH", "MOZAIKS_APP_WORKSPACE_PATH", "MOZAIKS_SECRETS_CONFIG_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MONGO_URI", "mongodb://127.0.0.1:1/cache-test")
    fake = _Clock()
    monkeypatch.setattr(parsed_file_cache, "monotonic", fake.monotonic)
    monkeypatch.setattr(parsed_file_cache, "time_ns", fake.time_ns)
    app_data._DATA_CONTRACT_CACHE.clear()
    app_secrets._SECRET_CONTRACT_CACHE.clear()
    yield fake
    app_data._DATA_CONTRACT_CACHE.clear()
    app_secrets._SECRET_CONTRACT_CACHE.clear()
    close_mongo_client()


@pytest.fixture
def reads(monkeypatch) -> Counter[str]:
    """Count real file reads by file name."""
    counts: Counter[str] = Counter()
    real_read_text, real_read_bytes = Path.read_text, Path.read_bytes

    def counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        counts[self.name] += 1
        return real_read_text(self, *args, **kwargs)

    def counting_read_bytes(self: Path) -> bytes:
        counts[self.name] += 1
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)
    return counts


@pytest.fixture
def windows_signature(monkeypatch) -> None:
    """Stat signatures without a change time, as on Windows.

    A same-size rewrite that restores the modification time is then invisible
    to stat on every platform, so the window and the revalidation bound, not
    a POSIX change-time tick, decide what a test observes.
    """
    monkeypatch.setattr(parsed_file_cache, "_signature", lambda stat: (stat.st_mtime_ns, stat.st_size, stat.st_ino))
    monkeypatch.setattr(parsed_file_cache, "_last_change_ns", lambda stat: stat.st_mtime_ns)


def _rewrite_keeping_timestamps(path: Path, text: str) -> None:
    """Replace a file's bytes in place and put back its exact timestamps."""
    before = path.stat()
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_mtime_ns, after.st_size, after.st_ino) == (before.st_mtime_ns, before.st_size, before.st_ino)


def test_repeat_data_contract_lookups_read_the_file_once(tmp_path, monkeypatch, reads):
    monkeypatch.setenv("PLATFORM_PATH", str(_workspace(tmp_path, _contract({"items": "items_v1"}))))
    ctx = SimpleNamespace(persistence=SimpleNamespace(literal_collection=lambda name: name))

    first = load_app_data_contract()
    for _ in range(200):
        assert load_app_data_contract() is first
        assert app_data_from_context(ctx).collection("items") == "items_v1"
        assert collection_name_for_alias("items") == "items_v1"
        assert known_data_aliases() == ("items",)
        assert DATA_COLLECTIONS["items"] == "items_v1"

    assert reads["contract.json"] == 1


def test_repeat_secret_lookups_read_the_policy_once_and_env_stays_live(tmp_path, monkeypatch, reads):
    monkeypatch.setenv("PLATFORM_PATH", str(_workspace(tmp_path, _contract({}))))
    monkeypatch.setenv("SERVICE_KEY", "first-value")

    for _ in range(200):
        assert resolve_secret("SERVICE_KEY") == "first-value"
        assert inspect_secret_config("SERVICE_KEY").declared
        get_mongo_client()
    # Environment values are not cached: a change applies on the next call.
    monkeypatch.setenv("SERVICE_KEY", "second-value")
    assert resolve_secret("SERVICE_KEY") == "second-value"
    monkeypatch.delenv("SERVICE_KEY")
    assert inspect_secret_config("SERVICE_KEY").source == "missing"

    assert reads["secrets.yaml"] == 1


def test_an_edited_data_contract_is_picked_up(tmp_path, monkeypatch, reads):
    app = _workspace(tmp_path, _contract({"items": "first_items"}))
    monkeypatch.setenv("PLATFORM_PATH", str(app))
    path = app / "data" / "contract.json"
    assert collection_name_for_alias("items") == "first_items"

    # Same size, new modification time.
    _write(path, json.dumps(_contract({"items": "other_items"})), seconds_ago=1800)
    assert collection_name_for_alias("items") == "other_items"
    # New size, same modification time.
    same_mtime = path.stat().st_mtime_ns
    _write(path, json.dumps(_contract({"items": "longer_items"})), seconds_ago=None)
    os.utime(path, ns=(same_mtime, same_mtime))
    assert path.stat().st_mtime_ns == same_mtime
    assert collection_name_for_alias("items") == "longer_items"
    assert load_app_data_contract() == _contract({"items": "longer_items"})

    assert reads["contract.json"] == 3


def test_an_edited_secret_contract_is_picked_up(tmp_path, monkeypatch, reads):
    app = _workspace(tmp_path, _contract({}))
    monkeypatch.setenv("PLATFORM_PATH", str(app))
    assert inspect_secret_config("SERVICE_KEY").declared
    assert not inspect_secret_config("OTHER_KEY").declared

    renamed = {**SECRETS, "secrets": [{"env": "MONGO_URI", "required": True}, {"env": "OTHER_KEY"}]}
    _write(app / "security" / "secrets.yaml", json.dumps(renamed), seconds_ago=1800)
    assert inspect_secret_config("OTHER_KEY").declared
    assert not inspect_secret_config("SERVICE_KEY").declared

    assert reads["secrets.yaml"] == 2


def test_a_file_written_moments_ago_is_reread_until_it_settles(tmp_path, clock, reads):
    # Two writes inside one filesystem timestamp tick share every timestamp
    # and the size, so a file inside the window is never trusted to the cache.
    path = _write(tmp_path / "contract.json", json.dumps(_contract({"items": "aaaa"})), seconds_ago=None)
    clock.wall_ns = time.time_ns()
    first = load_app_data_contract(contract_path=path)
    assert first == _contract({"items": "aaaa"})
    # A second load re-reads but reuses the parse: the bytes are unchanged.
    assert load_app_data_contract(contract_path=path) is first
    # The same-tick rewrite: same size, same modification time.
    _rewrite_keeping_timestamps(path, json.dumps(_contract({"items": "bbbb"})))
    assert load_app_data_contract(contract_path=path) == _contract({"items": "bbbb"})
    assert reads["contract.json"] == 3

    clock.wall_ns = None  # time passes and the file settles
    for _ in range(5):
        load_app_data_contract(contract_path=path)
    assert reads["contract.json"] == 4


def test_cache_eligibility_is_decided_before_the_read(tmp_path, clock, reads, windows_signature):
    """A read just inside the window must not be cached because the parse ended outside it."""
    path = _write(tmp_path / "policy.json", '{"key": "old-key"}', seconds_ago=1)
    clock.wall_ns = time.time_ns()  # the first read starts inside the window
    rewritten = []

    def slow_parse(raw: bytes) -> Any:
        # Same-tick rewrite while this parse runs; the parse ends past the window.
        if not rewritten:
            rewritten.append(True)
            _rewrite_keeping_timestamps(path, '{"key": "new-key"}')
            clock.wall_ns = None
        return parsed_file_cache.freeze_json(json.loads(raw))

    cache = parsed_file_cache.ParsedFileCache(slow_parse)
    assert cache.load(path) == {"key": "old-key"}
    assert cache.load(path) == {"key": "new-key"}
    assert cache.load(path) == {"key": "new-key"}
    assert reads["policy.json"] == 2


def test_a_timestamp_preserving_rewrite_is_seen_within_the_revalidation_bound(
    tmp_path, monkeypatch, clock, reads, windows_signature,
):
    """Old key to new key, same size, timestamps put back: the alias and the vault reference follow."""
    app = _workspace(tmp_path, _contract({"items": "old-key"}), secrets={
        "version": 1,
        "provider": {"type": "azure_key_vault", "azure_key_vault": {"vault_url": "https://example.vault.azure.net"}},
        "secrets": [{"env": "SERVICE_KEY", "azure_key_vault": {"secret_name": "old-key"}}],
    })
    monkeypatch.setenv("PLATFORM_PATH", str(app))
    monkeypatch.delenv("SERVICE_KEY", raising=False)
    monkeypatch.delenv("SERVICE_KEY_SECRET_NAME", raising=False)
    requested: list[str] = []

    def vault(_url: str) -> Any:
        return SimpleNamespace(get_secret=lambda name: requested.append(name) or SimpleNamespace(value="value"))

    assert collection_name_for_alias("items") == "old-key"
    resolve_secret("SERVICE_KEY", client_factory=vault)
    _rewrite_keeping_timestamps(app / "data" / "contract.json", json.dumps(_contract({"items": "new-key"})))
    secrets_path = app / "security" / "secrets.yaml"
    _rewrite_keeping_timestamps(secrets_path, secrets_path.read_text(encoding="utf-8").replace("old-key", "new-key"))

    # Windows has no change time to see this; POSIX sees it on the next call.
    clock.advance_past_revalidation()
    assert collection_name_for_alias("items") == "new-key"
    resolve_secret("SERVICE_KEY", client_factory=vault)
    assert requested == ["old-key", "new-key"]
    reads_after_revalidation = dict(reads)
    for _ in range(50):
        assert collection_name_for_alias("items") == "new-key"
        resolve_secret("SERVICE_KEY", client_factory=vault)
    assert dict(reads) == reads_after_revalidation


def test_a_slow_revalidation_cannot_extend_old_bytes_past_the_bound(
    tmp_path, monkeypatch, clock, reads, windows_signature,
):
    """A revalidator reads old bytes, the file is rewritten keeping its timestamps, the revalidator resumes later.

    No call returns bytes whose read started more than 5 s before it returns:
    the resumed call reads again rather than return what it read at t=5.
    """
    path = _write(tmp_path / "contract.json", json.dumps(_contract({"items": "old-key"})))
    old, new = _contract({"items": "old-key"}), _contract({"items": "new-key"})
    clock.monotonic_s = 0.0
    assert load_app_data_contract(contract_path=path) == old  # trusted at t=0
    counting_read_bytes = Path.read_bytes
    paused: list[bool] = []

    def read_then_pause(self: Path) -> bytes:
        raw = counting_read_bytes(self)
        if self == path and not paused:
            paused.append(True)
            _rewrite_keeping_timestamps(path, json.dumps(new))  # t=5, just after the read
            clock.monotonic_s = 11.0  # the revalidator resumes at t=11
        return raw

    monkeypatch.setattr(Path, "read_bytes", read_then_pause)
    clock.monotonic_s = parsed_file_cache.REVALIDATE_INTERVAL_S  # t=5: revalidation is due
    # The resumed call returns at t=11, 6 s after its read began: it must read again.
    assert load_app_data_contract(contract_path=path) == new
    for now in (12.0, 15.999):
        clock.monotonic_s = now
        assert load_app_data_contract(contract_path=path) == new, now
    assert reads["contract.json"] == 3  # t=0, the paused read at t=5, the re-read at t=11


def _stall_stat_call(monkeypatch, number: int, during_stall: Any) -> None:
    """Run ``during_stall`` inside the cache's ``number``-th stat from now on."""
    real_stat = parsed_file_cache._stat
    calls: list[Path] = []

    def stalling_stat(path: Path) -> os.stat_result:
        calls.append(path)
        if len(calls) == number:
            during_stall()
        return real_stat(path)

    monkeypatch.setattr(parsed_file_cache, "_stat", stalling_stat)


def test_a_stalled_confirming_stat_cannot_return_or_cache_stale_bytes(
    tmp_path, monkeypatch, clock, reads, windows_signature,
):
    """Codex round 4, miss path: read old bytes at t=5, rewrite, the confirming stat resumes at t=11."""
    path = _write(tmp_path / "contract.json", json.dumps(_contract({"items": "old-key"})))
    old, new = _contract({"items": "old-key"}), _contract({"items": "new-key"})
    clock.monotonic_s = 0.0
    assert load_app_data_contract(contract_path=path) == old

    def rewrite_and_stall() -> None:
        _rewrite_keeping_timestamps(path, json.dumps(new))
        clock.monotonic_s = 11.0

    # Stat 1 validates the expired entry at t=5; stat 2 confirms the bytes just read.
    _stall_stat_call(monkeypatch, 2, rewrite_and_stall)
    clock.monotonic_s = 5.0
    assert load_app_data_contract(contract_path=path) == new
    clock.monotonic_s = 12.0
    assert load_app_data_contract(contract_path=path) == new  # and new, not old, was cached
    assert reads["contract.json"] == 3


def test_a_stalled_stat_on_a_cache_hit_cannot_return_stale_bytes(
    tmp_path, monkeypatch, clock, reads, windows_signature,
):
    """Codex round 4, hit path: the entry is fresh when the call starts, 10 s old when its stat returns."""
    path = _write(tmp_path / "contract.json", json.dumps(_contract({"items": "old-key"})))
    old, new = _contract({"items": "old-key"}), _contract({"items": "new-key"})
    clock.monotonic_s = 0.0
    assert load_app_data_contract(contract_path=path) == old

    def rewrite_and_stall() -> None:
        _rewrite_keeping_timestamps(path, json.dumps(new))
        clock.monotonic_s = 10.0

    _stall_stat_call(monkeypatch, 1, rewrite_and_stall)
    clock.monotonic_s = 1.0
    assert load_app_data_contract(contract_path=path) == new
    assert reads["contract.json"] == 2


def _stall_reads_of(monkeypatch, target: Path) -> tuple[threading.Event, threading.Event]:
    """Make the next read of ``target`` wait for a release; return (reading, release)."""
    reading, release = threading.Event(), threading.Event()
    real_read_bytes = Path.read_bytes
    stalled: list[bool] = []

    def stalling_read(self: Path) -> bytes:
        if self.parent.name == target.parent.name and self.name == target.name and not stalled:
            stalled.append(True)
            reading.set()
            assert release.wait(30)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", stalling_read)
    return reading, release


def test_a_stalled_read_of_one_file_does_not_block_loads_of_another(tmp_path, monkeypatch):
    first = _write(tmp_path / "first" / "contract.json", json.dumps(_contract({"items": "first_items"})))
    second = _write(tmp_path / "second" / "contract.json", json.dumps(_contract({"items": "second_items"})))
    reading, release = _stall_reads_of(monkeypatch, first)
    results: dict[str, Any] = {}

    def load(name: str, path: Path) -> None:
        results[name] = load_app_data_contract(contract_path=path)

    stalled = threading.Thread(target=load, args=("first", first), daemon=True)
    other = threading.Thread(target=load, args=("second", second), daemon=True)
    try:
        stalled.start()
        assert reading.wait(10)
        other.start()
        other.join(10)
        assert not other.is_alive(), "a stalled file blocked a load of another file"
        assert results["second"] == _contract({"items": "second_items"})
        assert "first" not in results
    finally:
        release.set()
        stalled.join(10)
        other.join(10)
    assert results["first"] == _contract({"items": "first_items"})


def test_concurrent_first_loads_of_one_stalled_file_share_one_read_and_parse(tmp_path, monkeypatch, reads):
    path = _write(tmp_path / "shared" / "contract.json", json.dumps(_contract({"items": "shared_items"})))
    reading, release = _stall_reads_of(monkeypatch, path)
    cache = app_data._DATA_CONTRACT_CACHE
    results: list[Any] = []
    loaders = [
        threading.Thread(target=lambda: results.append(load_app_data_contract(contract_path=path)), daemon=True)
        for _ in range(2)
    ]
    try:
        loaders[0].start()
        assert reading.wait(10)
        loaders[1].start()
        deadline = time.monotonic() + 10
        # Wait until the second loader is queued on the file's lock, not reading.
        while not any(slot.users == 2 for slot in list(cache._path_locks.values())):
            assert time.monotonic() < deadline, "the second loader never queued on the file's lock"
            time.sleep(0.01)
    finally:
        release.set()
        for loader in loaders:
            loader.join(10)
    assert len(results) == 2 and results[0] is results[1]
    assert reads["contract.json"] == 1


def test_bytes_are_dated_from_the_read_start_not_the_parse_end(
    tmp_path, monkeypatch, clock, reads, windows_signature,
):
    """A 4 s read is returned, inside the bound, but its bytes expire 5 s after the read began."""
    path = _write(tmp_path / "contract.json", json.dumps(_contract({"items": "old-key"})))
    old, new = _contract({"items": "old-key"}), _contract({"items": "new-key"})
    clock.monotonic_s = 0.0
    assert load_app_data_contract(contract_path=path) == old
    counting_read_bytes = Path.read_bytes
    slowed: list[bool] = []

    def four_second_read(self: Path) -> bytes:
        raw = counting_read_bytes(self)
        if self == path and not slowed:
            slowed.append(True)
            _rewrite_keeping_timestamps(path, json.dumps(new))
            clock.monotonic_s += 4.0
        return raw

    monkeypatch.setattr(Path, "read_bytes", four_second_read)
    clock.monotonic_s = 5.0
    assert load_app_data_contract(contract_path=path) == old  # read at 5, returned at 9
    for now in (10.5, 13.9):  # 5.5 s and 8.9 s after that read began
        clock.monotonic_s = now
        assert load_app_data_contract(contract_path=path) == new, now
    assert reads["contract.json"] == 3


def test_reads_slower_than_the_bound_retry_then_return_the_freshest_uncached(
    tmp_path, monkeypatch, clock, reads, windows_signature,
):
    """When every attempt outlasts the interval, the last read is returned and not cached."""
    path = _write(tmp_path / "policy.json", '{"key": "v0"}')
    counting_read_bytes = Path.read_bytes
    slow = SimpleNamespace(on=True, version=0)

    def slow_read(self: Path) -> bytes:
        raw = counting_read_bytes(self)
        if self == path and slow.on:
            # This read takes longer than the interval, and the file moves on meanwhile.
            clock.monotonic_s += parsed_file_cache.REVALIDATE_INTERVAL_S + 1
            slow.version += 1
            _rewrite_keeping_timestamps(path, f'{{"key": "v{slow.version}"}}')
        return raw

    monkeypatch.setattr(Path, "read_bytes", slow_read)
    parses: list[bytes] = []

    def parse(raw: bytes) -> Any:
        parses.append(raw)
        return parsed_file_cache.freeze_json(json.loads(raw))

    cache = parsed_file_cache.ParsedFileCache(parse)
    attempts = parsed_file_cache._MAX_READ_ATTEMPTS
    assert cache.load(path) == {"key": f"v{attempts - 1}"}  # the last, freshest read
    assert reads["policy.json"] == attempts
    assert path not in cache._entries  # the exception is never cached

    slow.on = False
    assert cache.load(path) == {"key": f"v{attempts}"}  # re-read: nothing was cached
    assert cache.load(path) == {"key": f"v{attempts}"}  # a timely read is cached as usual
    assert reads["policy.json"] == attempts + 1
    assert len(parses) == attempts + 1


def test_an_older_read_never_replaces_a_newer_published_snapshot(tmp_path):
    cache: parsed_file_cache.ParsedFileCache[str] = parsed_file_cache.ParsedFileCache(bytes.decode)
    path = tmp_path / "contract.json"
    newer = parsed_file_cache._Entry((1, 2, 3), b"new", "newer", read_at=20.0, trusted=True)
    older = parsed_file_cache._Entry((1, 2, 3), b"old", "older", read_at=10.0, trusted=True)
    cache._publish(path, newer)
    cache._publish(path, older)
    assert cache._entries[path] is newer


@pytest.mark.skipif(os.name != "posix", reason="POSIX change time; Windows st_ctime is the creation time")
def test_posix_change_time_reveals_a_timestamp_preserving_rewrite_at_once(tmp_path, reads):
    path = _write(tmp_path / "contract.json", json.dumps(_contract({"items": "old-key"})))
    for _ in range(3):
        assert collection_name_for_alias("items", contract=load_app_data_contract(contract_path=path)) == "old-key"
    assert reads["contract.json"] == 1  # trusted: no revalidation is due
    time.sleep(0.05)  # a settled file's next change lands in a later change-time tick
    _rewrite_keeping_timestamps(path, json.dumps(_contract({"items": "new-key"})))
    assert collection_name_for_alias("items", contract=load_app_data_contract(contract_path=path)) == "new-key"
    assert reads["contract.json"] == 2


@pytest.mark.skipif(os.name != "posix", reason="POSIX change time; Windows st_ctime is the creation time")
def test_posix_recent_change_time_keeps_a_file_with_an_old_mtime_untrusted(tmp_path, clock, reads):
    # Setting an old mtime is itself a change: the change time is now, so a
    # rewrite in the same change-time tick would be invisible if trusted.
    path = _write(tmp_path / "contract.json", json.dumps(_contract({"items": "old-key"})), seconds_ago=3600)
    clock.wall_ns = time.time_ns()
    first = load_app_data_contract(contract_path=path)
    assert load_app_data_contract(contract_path=path) is first  # same bytes: the parse is reused
    assert reads["contract.json"] == 2  # but the file is re-read, because it is not trusted yet
    _rewrite_keeping_timestamps(path, json.dumps(_contract({"items": "new-key"})))
    assert load_app_data_contract(contract_path=path) == _contract({"items": "new-key"})
    assert reads["contract.json"] == 3


def test_revalidation_rereads_unchanged_bytes_without_reparsing(tmp_path, clock, reads):
    path = _write(tmp_path / "contract.json", json.dumps(_synthetic_contract(target_bytes=50_000)))
    first = load_app_data_contract(contract_path=path)
    for round_number in range(1, 4):
        for _ in range(20):
            assert load_app_data_contract(contract_path=path) is first
        assert reads["contract.json"] == round_number
        clock.advance_past_revalidation()
    # Each interval costs one read and a hash; the parsed object is reused.
    assert load_app_data_contract(contract_path=path) is first
    assert reads["contract.json"] == 4


def test_missing_and_invalid_files_fail_as_before_and_are_not_cached(tmp_path, reads):
    data_path = tmp_path / "data" / "contract.json"
    with pytest.raises(FileNotFoundError):
        load_app_data_contract(contract_path=data_path)
    _write(data_path, "{broken")
    for _ in range(2):
        with pytest.raises(json.JSONDecodeError):
            load_app_data_contract(contract_path=data_path)
    assert reads["contract.json"] == 2
    _write(data_path, json.dumps(_contract({"items": "repaired"})), seconds_ago=1800)
    assert collection_name_for_alias("items", contract=load_app_data_contract(contract_path=data_path)) == "repaired"

    secrets_path = tmp_path / "security" / "secrets.yaml"
    with pytest.raises(SecretContractError, match="does not exist"):
        load_secret_contract(contract_path=secrets_path)
    assert load_secret_contract(app_root=tmp_path / "no-policy") == {}
    _write(secrets_path, "secrets: [unclosed")
    for _ in range(2):
        with pytest.raises(SecretContractError, match="readable valid YAML"):
            load_secret_contract(contract_path=secrets_path)
    _write(secrets_path, json.dumps({"version": 1, "secrets": [{"env": "K", "value": "raw-test-value"}]}))
    for _ in range(2):
        with pytest.raises(SecretContractError) as error:
            load_secret_contract(contract_path=secrets_path)
        assert "raw-test-value" not in str(error.value)
    assert reads["secrets.yaml"] == 4


def test_callers_cannot_corrupt_the_cached_data_contract(tmp_path):
    contract_source = _synthetic_contract(target_bytes=20_000)
    path = _write(tmp_path / "contract.json", json.dumps(contract_source))
    contract = load_app_data_contract(contract_path=path)
    surfaces = contract["surfaces"]
    collection = surfaces[0]["collections"][0]

    mutations = [
        lambda: contract.__setitem__("injected", True),
        lambda: contract.__delitem__("surfaces"),
        lambda: contract.update({"surfaces": []}),
        lambda: contract.setdefault("aliases", []),
        lambda: contract.pop("surfaces"),
        lambda: contract.popitem(),
        lambda: contract.clear(),
        lambda: surfaces.append({}),
        lambda: surfaces.extend([{}]),
        lambda: surfaces.insert(0, {}),
        lambda: surfaces.pop(),
        lambda: surfaces.remove(surfaces[0]),
        lambda: surfaces.sort(key=str),
        lambda: surfaces.reverse(),
        lambda: surfaces.__setitem__(0, {}),
        lambda: surfaces.__delitem__(0),
        lambda: surfaces.__iadd__([{}]),
        lambda: surfaces.__imul__(2),
        lambda: collection.__setitem__("data_alias", "hijacked"),
        lambda: collection["fields"][0].update({"type": "int"}),
    ]
    for mutate in mutations:
        with pytest.raises(TypeError, match="read-only"):
            mutate()

    # Returned alias maps are the caller's own copy.
    aliases = aliases_from_data_contract(contract)
    aliases["module_0.entity_0"] = "hijacked"
    assert collection_name_for_alias("module_0.entity_0", contract=contract) == "module_0_entity_0"
    assert load_app_data_contract(contract_path=path) is contract
    assert json.loads(json.dumps(contract)) == contract_source

    # Existing isinstance guards still see dicts and lists, so readers such as
    # index application keep working on the shared view.
    assert isinstance(contract, dict) and isinstance(surfaces, list) and isinstance(collection, dict)
    assert len(_iter_indexed_collections(contract)) == 6 * len(contract_source["surfaces"])

    # Copies are plain and mutable, and never write through to the cache.
    for duplicate in (copy.deepcopy(contract), pickle.loads(pickle.dumps(contract))):
        assert type(duplicate) is dict and type(duplicate["surfaces"]) is list
        duplicate["surfaces"][0]["collections"][0]["data_alias"] = "changed"
    shallow = copy.copy(contract)
    assert type(shallow) is dict
    shallow["surfaces"] = []
    assert load_app_data_contract(contract_path=path) == contract_source


def test_callers_cannot_corrupt_the_cached_secret_policy(tmp_path, monkeypatch):
    path = _write(tmp_path / "secrets.yaml", json.dumps(SECRETS))
    policy = load_secret_contract(contract_path=path)
    for mutate in (
        lambda: policy["secrets"].append({"env": "INJECTED"}),
        lambda: policy["provider"].__setitem__("type", "azure_key_vault"),
        lambda: policy.__setitem__("secrets", []),
    ):
        with pytest.raises(TypeError, match="read-only"):
            mutate()

    assert isinstance(policy["provider"], dict) and isinstance(policy["secrets"], list)
    # The strict policy model still accepts the shared view.
    assert validate_secret_contract(policy).provider.type == "env"
    assert load_secret_contract(contract_path=path) == SECRETS
    monkeypatch.delenv("SERVICE_KEY", raising=False)
    assert inspect_secret_config("SERVICE_KEY", contract_path=path).source == "missing"


def test_read_only_values_serialize_like_plain_ones(tmp_path):
    data_path = _write(tmp_path / "contract.json", json.dumps(_synthetic_contract(target_bytes=5_000)))
    secrets_path = _write(tmp_path / "secrets.yaml", json.dumps(SECRETS))
    for cached in (load_app_data_contract(contract_path=data_path), load_secret_contract(contract_path=secrets_path)):
        plain = copy.deepcopy(cached)
        assert type(plain) is dict
        assert yaml.safe_dump(cached) == yaml.safe_dump(plain)
        assert yaml.dump(cached) == yaml.dump(plain)
        assert "!!python" not in yaml.dump(cached)
        assert yaml.safe_load(yaml.safe_dump(cached)) == plain
        assert json.dumps(cached, sort_keys=True) == json.dumps(plain, sort_keys=True)


def test_concurrent_threads_share_one_parse(tmp_path, monkeypatch, reads):
    monkeypatch.setenv("PLATFORM_PATH", str(_workspace(tmp_path, _synthetic_contract(target_bytes=200_000))))
    start = threading.Barrier(16)

    def worker(_: int) -> tuple[set[int], set[int]]:
        start.wait()
        contracts = {id(load_app_data_contract()) for _ in range(25)}
        policies = {id(load_secret_contract()) for _ in range(25)}
        return contracts, policies

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(worker, range(16)))

    assert len(set().union(*(contracts for contracts, _ in results))) == 1
    assert len(set().union(*(policies for _, policies in results))) == 1
    assert reads["contract.json"] == 1
    assert reads["secrets.yaml"] == 1


@pytest.mark.asyncio
async def test_concurrent_module_dispatch_parses_each_contract_once(tmp_path, monkeypatch, reads):
    """Eight actions dispatched at once, like a page's parallel reads."""
    from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor, ModuleRequest
    from tests.module_authority_test_helpers import trusted_framework_authority

    contract = _synthetic_contract()
    app = _workspace(tmp_path, contract)
    assert (app / "data" / "contract.json").stat().st_size >= 600_000
    monkeypatch.setenv("PLATFORM_PATH", str(app))
    aliases = [f"module_{index}.entity_0" for index in range(4)]

    class Billing:
        async def status(self, ctx: Any) -> dict[str, Any]:
            # As App Zero repositories do: a fresh alias view and database
            # handle for each collection the action touches.
            resolved = []
            for alias in aliases:
                resolved.append(app_data_from_context(ctx).collection_name_for_alias(alias))
                get_mongo_client()
                await asyncio.sleep(0)
            return {"success": True, "collections": resolved}

    executor = ModuleExecutor()
    executor.register("billing", Billing(), action_method_map={"status": "status"})
    request = ModuleRequest(
        module="billing", action="status", app_id="cache-test", authority=trusted_framework_authority(),
    )

    results = await asyncio.gather(*(executor.execute(request) for _ in range(8)))

    assert all(result.success for result in results), [result.error for result in results]
    assert {tuple(result.data["collections"]) for result in results} == {
        tuple(alias.replace(".", "_") for alias in aliases)
    }
    assert reads["contract.json"] == 1
    assert reads["secrets.yaml"] == 1


def test_app_zero_sized_contract_lookup_cost(tmp_path, reads):
    """Regression guard: a cached lookup costs a stat, not a 640 KB parse."""
    path = _write(tmp_path / "data" / "contract.json", json.dumps(_synthetic_contract()))
    size = path.stat().st_size
    assert size >= 600_000

    started = time.perf_counter()
    parsed = load_app_data_contract(contract_path=path)
    first_load = time.perf_counter() - started
    timings = []
    for _ in range(200):
        started = time.perf_counter()
        assert load_app_data_contract(contract_path=path) is parsed
        timings.append(time.perf_counter() - started)
    cached = statistics.median(timings)

    print(f"\n{size / 1024:.0f} KB data contract: first load {first_load * 1000:.2f} ms, "
          f"cached lookup median {cached * 1000:.3f} ms over 200 calls")
    assert reads["contract.json"] == 1
    assert cached * 10 < first_load


def test_default_paths_keep_root_priority_and_resolve_lazily(tmp_path, monkeypatch):
    without_contract = tmp_path / "selected" / "app"
    _write(without_contract / "app.json", "{}")
    with_contract = _workspace(tmp_path / "workspace", _contract({"items": "workspace_items"}))
    monkeypatch.setenv("PLATFORM_PATH", str(without_contract))
    monkeypatch.setenv("MOZAIKS_APP_WORKSPACE_PATH", str(with_contract))
    # The first root has no contract, so a later root that has one still wins.
    assert default_data_contract_path() == (with_contract / "data" / "contract.json").resolve()
    monkeypatch.delenv("MOZAIKS_APP_WORKSPACE_PATH")
    assert default_data_contract_path() == without_contract.resolve() / "data" / "contract.json"

    # The secret policy only ever uses the first root; later ones are never resolved.
    active = Mock(side_effect=AssertionError("later roots must not be resolved"))
    monkeypatch.setattr(app_secrets, "resolve_active_app_root", active)
    assert app_secrets.default_secret_contract_path(with_contract) == (
        with_contract.resolve() / "security" / "secrets.yaml"
    )
    active.assert_not_called()
