"""Credentialless kernel boundary canary. Only synthetic local sockets are used."""
import errno
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import sys
import tempfile


def probe_outside(address, port):
    with socket.socket() as candidate:
        candidate.settimeout(1)
        try:
            candidate.connect((address, port))
        except OSError as exc:
            return exc.errno in {errno.ENETUNREACH, errno.EHOSTUNREACH}
    return False


STAGES = {"namespace_setup", "loopback_setup", "denied_route", "loopback_probe",
          "child_identification", "teardown", "receipt", "invocation"}


class BoundaryFailure(RuntimeError):
    def __init__(self, stage):
        self.stage = stage if stage in STAGES else "receipt"


def inside(address, port):
    # Dependencies are installed before namespace entry. Only loopback is brought up.
    try:
        subprocess.run(["ip", "link", "set", "lo", "up"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        if {name for _, name in socket.if_nameindex()} != {"lo"}:
            raise BoundaryFailure("loopback_setup")
    except (OSError, subprocess.SubprocessError):
        raise BoundaryFailure("loopback_setup") from None
    try:
        if not probe_outside(address, port):
            raise BoundaryFailure("denied_route")
    except OSError:
        raise BoundaryFailure("denied_route") from None
    try:
        with socket.socket() as gateway:
            gateway.bind(("127.0.0.1", 0))
            gateway.listen()
            with socket.create_connection(gateway.getsockname(), timeout=1):
                peer, _ = gateway.accept()
                peer.close()
            print(json.dumps({"loopback_reachable": True, "outside_route_denied": True}), flush=True)
            signal.pause()
    except OSError:
        raise BoundaryFailure("loopback_probe") from None


def run():
    # A non-loopback TEST-NET address is used only inside the interface-free namespace.
    with tempfile.TemporaryDirectory(prefix="factory-egress-") as scratch:
        env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": scratch, "TMPDIR": scratch,
               "PYTHON_DOTENV_DISABLED": "1"}
        process = subprocess.Popen(
            ["unshare", "--user", "--map-root-user", "--net", "--pid", "--fork", "--kill-child=SIGKILL",
             "--mount-proc", "--", sys.executable, "-B", str(Path(__file__).resolve()),
             "--inside", "192.0.2.1", "9"],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, start_new_session=True,
        )
        child_fd = None
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                if not selector.select(8):
                    raise BoundaryFailure("namespace_setup")
            line = process.stdout.readline()
            if not line:
                raise BoundaryFailure("namespace_setup")
            value = json.loads(line)
            if isinstance(value, dict) and value.get("stage") in STAGES:
                raise BoundaryFailure(value["stage"])
            if value != {"loopback_reachable": True, "outside_route_denied": True}:
                raise BoundaryFailure("receipt")
            try:
                owned = Path(f"/proc/{process.pid}/task/{process.pid}/children").read_text().split()
                if len(owned) != 1:
                    raise BoundaryFailure("child_identification")
                child_fd = os.pidfd_open(int(owned[0]))
            except (OSError, ValueError):
                raise BoundaryFailure("child_identification") from None
            try:
                process.kill()
                process.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                raise BoundaryFailure("teardown") from None
            with selectors.DefaultSelector() as selector:
                selector.register(child_fd, selectors.EVENT_READ)
                if not selector.select(5):
                    raise BoundaryFailure("teardown")
            print(json.dumps({**value, "namespace_init_exited_after_wrapper_kill": True}))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            if child_fd is not None:
                os.close(child_fd)


if __name__ == "__main__":
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "--inside":
            inside(sys.argv[2], int(sys.argv[3]))
        elif len(sys.argv) == 1:
            run()
        else:
            raise BoundaryFailure("invocation")
    except (BoundaryFailure, OSError, ValueError, subprocess.SubprocessError) as exc:
        stage = exc.stage if isinstance(exc, BoundaryFailure) else "receipt"
        print(json.dumps({"boundary_passed": False, "stage": stage}), flush=True)
        raise SystemExit(1) from None
