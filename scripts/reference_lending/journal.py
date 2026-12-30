"""Pin the lending rehearsal's private local journal across meter callbacks.

Use a dedicated Linux filesystem outside the worker. The caller owns the
single-use admission, parent directory, lease, and independent reconciliation.
These checks can detect changes while the descriptors are open. They cannot
detect rollback of an entire disk after process loss or authorize a restart.
"""

from __future__ import annotations

import json
import os
import stat
from contextlib import ExitStack
from pathlib import Path


def require(ok: bool) -> None:
    if not ok:
        raise ValueError("Unverified lending journal")


class PinnedJournal:
    """Hold the original files until the caller exits. Never recreate a missing journal."""

    def __init__(self, stack: ExitStack, root: Path):
        self.stack, self.root = stack, root
        self.entries: dict[Path, tuple[int, bytes]] = {}
        require(root.is_absolute() and root.resolve(strict=True) == root)
        self.fd = self.hold(root, os.O_RDONLY | os.O_DIRECTORY)
        self.verify()
        os.fsync(self.hold(root.parent, os.O_RDONLY | os.O_DIRECTORY))

    def hold(self, path: Path, flags: int) -> int:
        if path in (self.root, self.root.parent):
            require(flags == os.O_RDONLY | os.O_DIRECTORY)
            fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC)
        else:
            require(path.parent == self.root and path.name not in {"", ".", ".."})
            require(flags in {os.O_RDONLY, os.O_RDWR | os.O_APPEND, os.O_WRONLY | os.O_CREAT | os.O_EXCL})
            fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                         0o600, dir_fd=self.fd)
        self.stack.callback(os.close, fd)
        return fd

    def capture(self, path: Path, expected: bytes | None = None) -> bytes:
        """Pin a small input or an empty append-only journal, with an exact initial readback."""
        require(path not in self.entries)
        flags = os.O_RDWR | os.O_APPEND if expected == b"" else os.O_RDONLY
        fd = self.hold(path, flags)
        require(stat.S_ISREG(os.fstat(fd).st_mode))
        data = os.pread(fd, 16385, 0)
        require(len(data) <= 16384 and (expected is None or data == expected))
        self.entries[path] = (fd, data)
        os.fsync(fd)
        os.fsync(self.fd)
        self.verify()
        return data

    def verify(self) -> None:
        folder = os.fstat(self.fd)
        require(self.root.resolve(strict=True) == self.root and os.path.samestat(folder, self.root.lstat())
                and folder.st_uid == os.geteuid() and stat.S_IMODE(folder.st_mode) == 0o700)
        for path, (fd, expected) in self.entries.items():
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_dev == folder.st_dev
                    and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600)
            require(os.path.samestat(info, os.stat(path.name, dir_fd=self.fd, follow_symlinks=False)))
            require(info.st_size == len(expected) and os.pread(fd, len(expected) + 1, 0) == expected)

    def append(self, path: Path, value: dict) -> None:
        """Require an intact prefix and durable file and directory before returning to the meter."""
        self.verify()
        fd, previous = self.entries[path]
        line = (json.dumps(value, separators=(",", ":"), allow_nan=False) + "\n").encode()
        require(os.write(fd, line) == len(line))
        os.fsync(fd)
        os.fsync(self.fd)
        self.entries[path] = (fd, previous + line)
        self.verify()
