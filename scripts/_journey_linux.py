"""Linux lifetime owner for trusted, same-user journey processes.

One single-threaded subreaper per role. The controller never becomes a
subreaper and does not acquire or signal unrelated application children.
The private pipe cancels all roles. A controller pidfd covers abrupt death
even if another process has inherited a copy of the pipe.
"""

from __future__ import annotations

import ctypes
import math
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import BinaryIO

_SET_CHILD_SUBREAPER = 36
_GET_CHILD_SUBREAPER = 37
_WALL = 0x40000000  # Linux wait(2): include children with non-SIGCHLD exit signals.
_READY = b"R"
_CLEAN = b"C"


def _parent(pid: int) -> int:
    # The command name in stat may itself contain spaces and parentheses.
    return int(Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[1])


def _descendant(pid: int, roots: dict[int, subprocess.Popen]) -> bool:
    # Pin the whole live chain. A vanished or recycled ancestor is inconclusive.
    with ExitStack() as stack:
        poll = select.poll()
        seen = set()
        try:
            while pid > 0 and pid not in seen:
                seen.add(pid)
                fd = os.pidfd_open(pid)
                stack.callback(os.close, fd)
                poll.register(fd, select.POLLIN)
                if pid in roots:
                    return roots[pid].poll() is None and not poll.poll(0)
                pid = _parent(pid)
        except (OSError, IndexError, ValueError, OverflowError):
            return False
    return False


class LinuxOwner:
    def __init__(self, deadline: float, cleanup_timeout: float) -> None:
        self._deadline = deadline
        self._cleanup_timeout = cleanup_timeout
        self._roots: dict[int, subprocess.Popen] = {}
        self._controller = os.pidfd_open(os.getpid())
        try:
            self._stop, self._writer = os.pipe()
        except BaseException:
            os.close(self._controller)
            raise

    def spawn(self, output: BinaryIO, env: Mapping[str, str] | None) -> subprocess.Popen:
        return subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-S",
                str(Path(__file__).resolve()),
                str(os.getpid()),
                str(self._controller),
                str(self._stop),
                str(self._deadline),
                str(self._cleanup_timeout),
            ],
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.PIPE,
            env=dict(env) if env is not None else None,
            pass_fds=(self._controller, self._stop),
            start_new_session=True,
        )

    def assign(self, process: subprocess.Popen) -> None:
        assert process.stderr is not None
        poll = select.poll()
        poll.register(process.stderr, select.POLLIN)
        delay = min(5.0, self._deadline - time.monotonic())
        if delay <= 0 or not poll.poll(math.ceil(delay * 1000)) or process.stderr.read(1) != _READY:
            raise RuntimeError("Linux process ownership unavailable")
        self._roots[process.pid] = process

    def contains(self, pid: int) -> bool:
        return _descendant(pid, self._roots)

    def stop(self, deadline: float) -> bool:
        # Guardians only poll, so one byte wakes all of them even if a fork
        # elsewhere in the controller has inherited the writer.
        clean = True
        try:
            os.write(self._writer, b"x")
        except OSError:
            clean = False
        for fd in (self._writer, self._stop, self._controller):
            try:
                os.close(fd)
            except OSError:
                clean = False
        return clean  # The caller also checks every exit and receipt by deadline.

    @staticmethod
    def confirmed(process: subprocess.Popen) -> bool:
        assert process.stderr is not None
        return process.returncode == 0 and process.stderr.read(1) == _CLEAN


def _arm(controller: int) -> None:
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    active = ctypes.c_int()
    if (
        prctl(_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0
        or prctl(_GET_CHILD_SUBREAPER, ctypes.byref(active), 0, 0, 0) != 0
        or active.value != 1
    ):
        raise RuntimeError("Subreaper setup failed")
    pid = os.getpid()
    if (
        os.getppid() != controller
        or _parent(pid) != controller
        or str(pid) not in os.listdir("/proc")
    ):
        raise RuntimeError("Owner or procfs mismatch")
    fd = os.pidfd_open(pid)
    try:
        signal.pidfd_send_signal(fd, 0)
        try:
            os.waitid(os.P_PIDFD, fd, os.WEXITED | os.WNOHANG | os.WNOWAIT | _WALL)
        except ChildProcessError:
            return  # The running guardian cannot be its own child.
        raise RuntimeError("Unexpected wait result")
    finally:
        os.close(fd)


def _reap(payload: subprocess.Popen | None) -> bool:
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG | _WALL)
        except ChildProcessError:
            return True
        if not pid:
            return False
        if payload is not None and payload.pid == pid:
            payload.returncode = os.waitstatus_to_exitcode(status)


def _stop_children(deadline: float, payload: subprocess.Popen | None) -> bool:
    # Reap one generation at a time. An empty process listing is never proof.
    while time.monotonic() < deadline:
        if _reap(payload):
            return True
        for name in os.listdir("/proc"):
            if not name.isdecimal():
                continue
            try:
                pid = int(name)
                if _parent(pid) != os.getpid():
                    continue
                fd = os.pidfd_open(pid)
                try:
                    # Only a waitable direct child can be signalled. The handle
                    # refers to that specific task even if the PID is recycled.
                    if (
                        os.waitid(os.P_PIDFD, fd, os.WEXITED | os.WNOHANG | os.WNOWAIT | _WALL)
                        is None
                    ):
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                finally:
                    os.close(fd)
            except (ChildProcessError, OSError, ValueError, IndexError):
                continue  # Recheck with waitpid. Persistent uncertainty times out.
        time.sleep(0.01)
    return False


def _guard(controller: int, owner_fd: int, stop_fd: int, deadline: float, grace: float) -> int:
    import json

    _arm(controller)
    poll = select.poll()
    for fd in (owner_fd, stop_fd):
        poll.register(fd, select.POLLIN)
        os.set_inheritable(fd, False)
    if poll.poll(0) or time.monotonic() >= deadline:
        return 125
    os.write(2, _READY)
    poll.register(0, select.POLLIN)
    request = bytearray()
    payload = None
    reported = False
    failed = False
    try:
        while (left := deadline - time.monotonic()) > 0:
            events = poll.poll(min(50, math.ceil(left * 1000)))
            if any(fd != 0 for fd, _ in events):
                break
            if events:
                block = os.read(0, 65536)
                if not block:
                    break
                request.extend(block)
                if not request.endswith(b"\n"):
                    continue
                poll.unregister(0)
                command = json.loads(request)
                if poll.poll(0) or time.monotonic() >= deadline:
                    break
                payload = subprocess.Popen(
                    command["argv"],
                    cwd=command["cwd"],
                    stdin=subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                )
                os.write(2, b"started\n")
            if payload is not None:
                _reap(payload)
                if not reported and payload.returncode is not None:
                    os.write(2, f"{payload.returncode}\n".encode())
                    reported = True
    except (ValueError, KeyError, OSError):
        failed = True
    finally:
        # Snapshot an already-finished payload before initiating any kills.
        # Cancellation and a real exit code of 125 must be distinguishable.
        try:
            _reap(payload)
            status = payload.returncode if payload is not None else None
        finally:
            clean = _stop_children(time.monotonic() + grace, payload)
    if not reported:
        if failed or payload is None:
            os.write(2, b"125\n")
        elif status is None:
            os.write(2, b"cancelled\n")
        else:
            os.write(2, f"{status}\n".encode())
    if not clean:
        return 125
    os.write(2, _CLEAN)
    return 0


if __name__ == "__main__":
    try:
        result = _guard(
            int(sys.argv[1]),
            int(sys.argv[2]),
            int(sys.argv[3]),
            float(sys.argv[4]),
            float(sys.argv[5]),
        )
    except Exception:
        result = 125
    raise SystemExit(result)
