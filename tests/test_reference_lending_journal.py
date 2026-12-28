"""Lending meter filesystem checks. The only upstream is a test double."""

import json
import os
import stat
import sys
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path

import pytest

from scripts.reference_lending import rehearsal
from scripts.reference_lending.journal import PinnedJournal

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Native Linux operator filesystem")


@pytest.fixture
def journal(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    path = root / "meter.jsonl"
    path.touch(mode=0o600)
    with ExitStack() as stack:
        guard = PinnedJournal(stack, root)
        guard.capture(path, b"")
        yield guard, path


def test_record_is_verified_and_synced_before_return(journal, monkeypatch):
    guard, path = journal
    calls = []
    sync = os.fsync

    def trace(fd):
        sync(fd)
        calls.append(os.fstat(fd).st_ino)

    monkeypatch.setattr(os, "fsync", trace)
    for phase in ("attempt", "result"):
        guard.append(path, {"phase": phase})
        assert calls[-2:] == [path.stat().st_ino, path.parent.stat().st_ino]
    assert [json.loads(line)["phase"] for line in path.read_bytes().splitlines()] == ["attempt", "result"]


@pytest.mark.parametrize("fault", ["file", "directory", "short_write"])
def test_failed_record_blocks_send(journal, fault, monkeypatch):
    guard, path = journal
    sync = os.fsync

    def fail(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) == (fault == "directory"):
            raise OSError("fault")
        sync(fd)

    if fault == "short_write":
        monkeypatch.setattr(os, "write", lambda fd, data: len(data) - 1)
    else:
        monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises((ValueError, OSError)):
        guard.append(path, {"phase": "attempt"})
        pytest.fail("Reservation returned to caller")
    if fault != "short_write":
        with pytest.raises(ValueError):
            guard.verify()


@pytest.mark.parametrize("fault", ["missing", "replace", "link", "alias", "chmod", "shared", "rewrite", "move"])
def test_cannot_reset_or_redirect_existing_evidence(journal, fault):
    guard, path = journal
    guard.append(path, {"phase": "attempt"})
    previous = path.read_bytes()
    other = path.parent / "other"
    if fault == "missing":
        path.unlink()
    elif fault in {"replace", "alias"}:
        path.rename(other)
        if fault == "alias":
            path.symlink_to(other)
        else:
            path.touch(mode=0o600)
            path.write_bytes(previous)
    elif fault == "link":
        other.hardlink_to(path)
    elif fault == "chmod":
        path.chmod(0o640)
    elif fault == "shared":
        path.parent.chmod(0o750)
    elif fault == "move":
        path.parent.rename(path.parent.with_name("moved"))
    else:
        path.write_bytes(b"X" + previous[1:])
    with pytest.raises((ValueError, OSError)):
        guard.append(path, {"phase": "result"})
    if fault in {"move", "missing"}:
        assert not path.exists()
    if fault in {"replace", "alias", "link"}:
        assert other.read_bytes() == previous


def test_pin_requires_same_directory_and_one_capture(journal):
    guard, path = journal
    with pytest.raises(ValueError):
        guard.capture(path, b"")
    with pytest.raises(ValueError):
        guard.capture(path.parent.parent / "other", b"")
    with pytest.raises(ValueError):
        guard.hold(path, os.O_WRONLY | os.O_TRUNC)


@pytest.mark.asyncio
@pytest.mark.parametrize("substitution", [None, "allowance", "claim", "journal"])
async def test_rehearsal_checks_original_files_before_reporting_zero(tmp_path, monkeypatch, substitution):
    root = tmp_path / "fixture"
    root.mkdir(mode=0o700)

    @asynccontextmanager
    async def transport(gateway):
        assert gateway.budget_nusd == 0 and gateway.attempts == 0
        yield

    monkeypatch.setattr(rehearsal, "_serve_zero", transport)

    monkeypatch.chdir(tmp_path)

    async def rehearse():
        async with rehearsal.zero_gateway(Path(root.name)):
            path = root / "fixture.jsonl"
            if substitution:
                path = {"allowance": rehearsal.meter._allowance_path(path),
                        "claim": rehearsal.meter._claim_path(path), "journal": path}[substitution]
                original = path.read_bytes()
                path.rename(root / "previous")
                path.touch(mode=0o600)
                path.write_bytes(original)

    if substitution:
        with pytest.raises(ValueError, match="Unverified lending journal"):
            await rehearse()
    else:
        await rehearse()
        assert (root / "fixture.jsonl").read_bytes() == b""


@pytest.mark.asyncio
async def test_symlinked_output_ancestor_refused_before_admission(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    owned = real / "fixture"
    owned.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="Unverified lending journal"):
        async with rehearsal.zero_gateway(alias / "fixture"):
            pytest.fail("Redirected journal accepted")
    assert list(owned.iterdir()) == []
