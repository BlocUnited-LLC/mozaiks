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


def inside(address, port):
    # Dependencies are installed before namespace entry. Only loopback is brought up.
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise RuntimeError("unexpected network interface")
    if not probe_outside(address, port):
        raise RuntimeError("outside route was not denied by the kernel")
    with socket.socket() as gateway:
        gateway.bind(("127.0.0.1", 0))
        gateway.listen()
        with socket.create_connection(gateway.getsockname(), timeout=1):
            peer, _ = gateway.accept()
            peer.close()
        print(json.dumps({"loopback_reachable": True, "outside_route_denied": True}), flush=True)
        signal.pause()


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
                    raise RuntimeError("boundary readiness deadline exceeded")
            line = process.stdout.readline()
            if not line:
                raise RuntimeError("runner denied namespace creation or loopback setup")
            value = json.loads(line)
            if value != {"loopback_reachable": True, "outside_route_denied": True}:
                raise RuntimeError("unexpected canary receipt")
            owned = Path(f"/proc/{process.pid}/task/{process.pid}/children").read_text().split()
            if len(owned) != 1:
                raise RuntimeError("expected exactly one namespace init process")
            child_fd = os.pidfd_open(int(owned[0]))
            process.kill()
            process.wait(timeout=5)
            with selectors.DefaultSelector() as selector:
                selector.register(child_fd, selectors.EVENT_READ)
                if not selector.select(5):
                    raise RuntimeError("namespace init survived supervisor loss")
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
            raise RuntimeError("unexpected invocation")
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        print(json.dumps({"boundary_passed": False}), file=sys.stderr)
        raise SystemExit(1) from None
