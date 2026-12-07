"""Test-only Docker network witness. Run with an already-loaded Python image ID."""
import argparse
import json
import re
import signal
import subprocess
import tempfile
import uuid


GATEWAY = """
import socket
with socket.socket() as listener:
    listener.settimeout(25)
    listener.bind(('0.0.0.0', 8765))
    listener.listen()
    with listener.accept()[0] as client:
        client.settimeout(2)
        if client.recv(16) != b'fixture':
            raise SystemExit(1)
        client.sendall(b'ok')
"""

WORKER = """
import errno, socket, time
with socket.socket() as direct:
    direct.settimeout(2)
    try:
        direct.connect(('192.0.2.1', 9))
    except OSError as failure:
        if failure.errno not in {errno.ENETUNREACH, errno.EHOSTUNREACH}:
            raise
    else:
        raise SystemExit('unexpected route')
for attempt in range(12):
    try:
        with socket.create_connection(('gateway', 8765), timeout=1) as channel:
            channel.sendall(b'fixture')
            if channel.recv(8) != b'ok':
                raise SystemExit(1)
        break
    except ConnectionRefusedError:
        time.sleep(0.25)
else:
    raise SystemExit(1)
"""


def docker(*args, check=True):
    with tempfile.TemporaryDirectory(prefix="fixture-docker-config-") as config:
        return subprocess.run(
            ["docker", "--config", config, "--host", "unix:///var/run/docker.sock", *args],
            check=check, timeout=15, text=True, stdin=subprocess.DEVNULL, capture_output=True,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
        )


def object_id(value):
    if re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("unexpected Docker object identity")
    return value


def verified_config(container, network):
    host = container["HostConfig"]
    config = container["Config"]
    return (set(container["NetworkSettings"]["Networks"]) == {network}
            and host["CapDrop"] == ["ALL"] and not host["CapAdd"]
            and not host["Privileged"] and not container["Mounts"]
            and not host["PortBindings"] and host["ReadonlyRootfs"]
            and host["RestartPolicy"]["Name"] == "no"
            and "no-new-privileges" in host["SecurityOpt"]
            and config["User"] == "65534:65534")


def main(image):
    if re.fullmatch(r"sha256:[0-9a-f]{64}", image) is None:
        raise ValueError("use an already-loaded immutable local image ID")
    if (data := json.loads(docker("image", "inspect", image).stdout)[0])["Id"] != image or data["Config"].get("Volumes"):
        raise RuntimeError("approved image identity and no declared volumes required")
    label = "org.mozaiks.test-boundary=" + uuid.uuid4().hex
    network_name = "factory-boundary-" + label.split("=")[1]
    owned = []
    network_id = None
    try:
        network_id = object_id(docker("network", "create", "--internal", "--label", label, network_name).stdout.strip())
        net = json.loads(docker("network", "inspect", network_id).stdout)[0]
        if net["Id"] != network_id or net["Internal"] is not True or net["EnableIPv6"]:
            raise RuntimeError("internal-only IPv4 network required")
        for alias, script in [("gateway", GATEWAY), ("worker", WORKER)]:
            identity = object_id(docker(
                "create", "--pull=never", "--network", network_name, "--network-alias", alias,
                "--label", label, "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--read-only", "--user", "65534:65534", "--restart=no",
                "--pids-limit=32", "--memory=128m", "--entrypoint", "python3", image,
                "-I", "-B", "-c", script,
            ).stdout.strip())
            owned.append(identity)
            data = json.loads(docker("inspect", identity).stdout)[0]
            if data["Id"] != identity or not verified_config(data, network_name):
                raise RuntimeError("container isolation differs")
        for identity in owned:
            docker("start", identity)
        for identity in reversed(owned):
            if docker("wait", identity).stdout.strip() != "0":
                raise RuntimeError("boundary probe failed")
        print(json.dumps({"inert_gateway_reached": True, "direct_route_denied": True}))
    finally:
        # Host supervisor owns removal, independent of the two workload processes.
        # The workloads do not have a daemon socket or any credentials.
        for identity in reversed(owned):
            docker("rm", "-f", identity, check=False)
        if network_id:
            docker("network", "rm", network_id, check=False)
        gone = all(not docker("ps", "-aq", "--no-trunc", "--filter", f"id={identity}").stdout.strip()
                   for identity in owned)
        gone = gone and (network_id is None or not docker("network", "ls", "-q", "--no-trunc",
                                                         "--filter", f"id={network_id}").stdout.strip())
        if not gone:
            raise RuntimeError("exact owned cleanup not verified")
        print(json.dumps({"owned_resources_absent": True}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("image")
    def stop(_signum, _frame):
        raise SystemExit(124)
    signal.signal(signal.SIGTERM, stop)
    try:
        main(parser.parse_args().image)
    except subprocess.CalledProcessError as error:
        # No captured daemon output or object identifier enters the public log.
        print(json.dumps({"boundary_passed": False, "failure": "docker_command",
                          "operation": error.cmd[5] if len(error.cmd) > 5 and error.cmd[5] in
                          {"image", "network", "create", "inspect", "start", "wait", "rm", "ps"} else "unknown"}))
        raise SystemExit(1) from None
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
        print(json.dumps({"boundary_passed": False, "failure": "probe_or_cleanup"}))
        raise SystemExit(1) from None
