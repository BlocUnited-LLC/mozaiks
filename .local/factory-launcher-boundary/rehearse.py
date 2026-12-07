"""Local boot/forced-loss slice. Use only the reviewed, preloaded preview image."""
import argparse
import importlib.util
import json
import ipaddress
import socket
from pathlib import Path
import re
import subprocess
import tempfile
import sys
import time
from uuid import uuid4


STUDIO_ENV = {
    "HOME": "/tmp", "PYTHON_DOTENV_DISABLED": "1",
    "AUTH_ENABLED": "true", "AUTH_PROVIDER": "keycloak",
    "KEYCLOAK_URL": "http://fixture-keycloak:8080",
    "KEYCLOAK_REALM": "native-fixture", "KEYCLOAK_CLIENT_ID": "native-studio",
    "KEYCLOAK_APP_ID_CLAIM": "app_id", "KEYCLOAK_TENANT_ID_CLAIM": "tenant_id",
    "MOZAIKS_OIDC_AUTHORITY": "http://fixture-keycloak:8080/realms/native-fixture",
    "VITE_OIDC_AUTHORITY": "http://fixture-keycloak:8080/realms/native-fixture",
    "VITE_OIDC_CLIENT_ID": "native-studio",
    "VITE_OIDC_REDIRECT_URI": "http://127.0.0.1:4187/auth/callback",
    "FRONTEND_URL": "http://127.0.0.1:4187", "REACT_DEV_ORIGIN": "http://127.0.0.1:4187",
    "MOZAIKS_BACKEND_URL": "http://127.0.0.1:8000",
    "PLATFORM_PATH": "/opt/mozaiks/factory_app/app",
    "MOZAIKS_WORKFLOWS_PATH": "/opt/mozaiks/factory_app/workflows",
    "MOZAIKS_GENERATED_ARTIFACTS_PATH": "/tmp/generated",
    "LOGS_BASE_DIR": "/tmp/logs",
    "MONGO_URI": "mongodb://fixture-mongo:27017/mozaiksai",
    "MOZAIKS_PREVIEW_PROVIDER": "docker",
    "LLM_PRIMARY_API_TYPE": "openai", "LLM_PRIMARY_MODEL": "gpt-5-nano",
    "LLM_PRIMARY_BASE_URL": "http://fixture-gateway:8765/v1",
    "LLM_PRIMARY_API_KEY": "factory-inert-fixture", "LLM_MAX_TOKENS": "4096",
}


def container_args(image, network, label, alias, entry, command, settings, extra=()):
    args = ["create", "--pull=never", "--network", network,
            "--label", label, "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--read-only", "--user", "65534:65534", "--restart=no",
            "--pids-limit=256", "--memory=1536m", "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=256m,mode=1777"]
    if not network.startswith("container:"):
        args.extend(("--network-alias", alias))
    for key, value in settings.items():
        args.extend(("--env", f"{key}={value}"))
    return [*args, *extra, "--entrypoint", entry, image, *command]


def readiness(docker, identity, *, gateway=False):
    deadline = time.monotonic() + 30
    check = """import urllib.request
with urllib.request.urlopen('http://127.0.0.1:8000/api/shell-config', timeout=2) as response:
    assert response.status == 200
"""
    if gateway:
        check = """import json, urllib.request
with urllib.request.urlopen('http://fixture-gateway:8765/fixture/ready', timeout=2) as response:
    assert json.load(response) == {'ready': True, 'synthetic_posts': 0, 'admitted': 0}
"""
    while time.monotonic() < deadline:
        if docker("exec", identity, "python3", "-I", "-B", "-c", check, check=False).returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError("gateway_readiness" if gateway else "studio_readiness")


ISOLATED_OPTION = "com.docker.network.bridge.gateway_mode_ipv4"


def isolated_network(config, identity):
    return (
        config["Id"] == identity and config["Internal"] is True
        and config["Driver"] == "bridge" and config["EnableIPv6"] is False
        and config["Options"].get(ISOLATED_OPTION) == "isolated"
    )


def verify_host_and_outside_denied(docker, studio):
    bridge = json.loads(docker("network", "inspect", "bridge").stdout)[0]
    address, = [str(ipaddress.IPv4Address(item["Gateway"]))
                for item in bridge["IPAM"]["Config"] if "." in item.get("Gateway", "")]
    probe = """import socket, sys
for address, port in [(sys.argv[1], int(sys.argv[2])), ('192.0.2.1', 9)]:
    try:
        with socket.create_connection((address, port), timeout=2):
            pass
    except OSError:
        continue
    raise SystemExit(1)
"""
    with socket.socket(socket.AF_INET) as listener:
        listener.bind((address, 0))
        listener.listen()
        port = listener.getsockname()[1]
        # Positive control: the host listener exists and accepts TCP connections.
        with socket.create_connection((address, port), timeout=1):
            accepted, _ = listener.accept()
            accepted.close()
        docker("exec", studio, "python3", "-I", "-B", "-c", probe, address, str(port))
    print(json.dumps({"phase": "egress_probes", "host_listener_denied": True,
                      "outside_route_denied": True}), flush=True)


def browser_turn(identity, owner):
    # Send only disposable credentials through a private stdin pipe.
    with tempfile.TemporaryDirectory(prefix="fixture-docker-config-") as config:
        result = subprocess.run(
            ["docker", "--config", config, "--host", "unix:///var/run/docker.sock",
             "exec", "-i", identity, "node", "/opt/mozaiks-fixture/studio-value-interview.mjs",
             "/opt/mozaiks/web_shell/package.json", "--stdin"],
            input=owner.read_text(), text=True, capture_output=True, timeout=70,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
        )
    if result.returncode or json.loads(result.stdout) != {
        "phase": "studio_value_interview", "typed_ack_visible": True,
        "synthetic_posts": 1, "admitted": 1,
    }:
        raise RuntimeError("authenticated_studio_turn")
    print(result.stdout.strip(), flush=True)


STUDIO_COMMAND = """
set -eu
python3 -B -m uvicorn mozaiksai.hosts.studio:app --host 127.0.0.1 --port 8000 --no-access-log &
cd /opt/mozaiks/web_shell
exec npm run dev -- --host 127.0.0.1 --port 4187 --strictPort
"""


def run(helpers, image, gateway_image, keycloak_image, browser_image, identity_dir):
    docker, object_id = helpers.docker, helpers.object_id
    data = json.loads(docker("image", "inspect", image).stdout)[0]
    if data["Id"] != image or data["Config"].get("Volumes"):
        raise RuntimeError("image_contract")
    gateway_data = json.loads(docker("image", "inspect", gateway_image).stdout)[0]
    if gateway_data["Id"] != gateway_image or gateway_data["Config"].get("Volumes"):
        raise RuntimeError("gateway_image_contract")
    name = "factory-studio-" + uuid4().hex
    label = "org.mozaiks.test-boundary=" + name
    owned = []
    network = None
    try:
        network = object_id(docker("network", "create", "--internal", "--driver", "bridge",
                                   "--opt", f"{ISOLATED_OPTION}=isolated", "--label", label, name).stdout.strip())
        net = json.loads(docker("network", "inspect", network).stdout)[0]
        if not isolated_network(net, network):
            raise RuntimeError("network_boundary")
        realm_path = (identity_dir / "realm.json").resolve(strict=True)
        realm_mount = "/opt/keycloak/data/import/native-fixture.json"
        settings = [
            ("fixture-mongo", image, "timeout", ["-k", "5s", "150s", "mongod", "--dbpath", "/tmp",
                                                 "--bind_ip_all", "--quiet"], {}, []),
            ("fixture-gateway", gateway_image, "timeout",
             ["-k", "5s", "150s", "python3", "-B", "/opt/factory-inert-gateway/gateway.py"], {}, []),
            ("fixture-keycloak", keycloak_image, "timeout",
             ["-k", "5s", "150s", "/opt/keycloak/bin/kc.sh", "start-dev", "--import-realm",
              "--hostname", "http://fixture-keycloak:8080"], {},
             ["--tmpfs", "/opt/keycloak/data:rw,nosuid,nodev,size=128m,mode=1777",
              "--mount", f"type=bind,source={realm_path},target={realm_mount},readonly"]),
            ("studio", image, "timeout", ["-k", "5s", "150s", "sh", "-c", STUDIO_COMMAND],
             STUDIO_ENV, ["--tmpfs", "/opt/mozaiks/web_shell/node_modules/.vite:rw,nosuid,nodev,size=128m,mode=1777"]),
            ("browser", browser_image, "sleep", ["150"], {"HOME": "/tmp"}, []),
        ]
        for alias, service_image, entry, cmd, env, extra in settings:
            network_mode = f"container:{owned[-1]}" if alias == "browser" else name
            identity = object_id(docker(*container_args(service_image, network_mode, label, alias, entry, cmd, env, extra)).stdout.strip())
            owned.append(identity)
            observed = json.loads(docker("inspect", identity).stdout)[0]
            mounts = observed["Mounts"]
            if alias == "fixture-keycloak":
                binds = [mount for mount in mounts if mount["Type"] == "bind"]
                if len(binds) != 1 or binds[0]["Source"] != str(realm_path) or (
                    binds[0]["Destination"] != realm_mount or binds[0]["RW"] is not False
                ):
                    raise RuntimeError("realm_mount_contract")
            elif any(mount["Type"] != "tmpfs" for mount in mounts):
                raise RuntimeError("unexpected_bind")
            if alias == "browser":
                if observed["HostConfig"]["NetworkMode"] != network_mode or observed["NetworkSettings"]["Networks"]:
                    raise RuntimeError("browser_network_namespace")
                # The browser has no network of its own. The Studio network was
                # independently verified before the browser container was created.
                observed["NetworkSettings"]["Networks"] = {name: {}}
            if observed["Id"] != identity or not helpers.verified_config({**observed, "Mounts": []}, name):
                raise RuntimeError("container_boundary")
        mongo, gateway, keycloak, studio, browser = owned
        for identity in (mongo, gateway, keycloak, studio, browser):
            docker("start", identity)
        verify_host_and_outside_denied(docker, studio)
        readiness(docker, studio, gateway=True)
        print(json.dumps({"phase": "inert_gateway_ready"}), flush=True)
        readiness(docker, studio)
        print(json.dumps({"phase": "studio_shell_ready"}), flush=True)
        wait_code = """import json, urllib.request
with urllib.request.urlopen('http://fixture-keycloak:8080/realms/native-fixture/.well-known/openid-configuration', timeout=2) as token:
    assert json.load(token)['issuer'] == 'http://fixture-keycloak:8080/realms/native-fixture'
with urllib.request.urlopen('http://127.0.0.1:4187/login', timeout=2) as frontend:
    assert frontend.status == 200
"""
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if docker("exec", studio, "python3", "-I", "-B", "-c", wait_code, check=False).returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("browser_fixture_readiness")
        browser_turn(browser, identity_dir / "owner.json")
        docker("kill", "--signal", "KILL", studio)
        if docker("wait", studio).stdout.strip() != "137":
            raise RuntimeError("forced_loss")
        print(json.dumps({"phase": "studio_container_killed"}), flush=True)
    finally:
        # Host-side supervisor, separate from the launcher being killed.
        for identity in reversed(owned):
            docker("rm", "-f", identity, check=False)
        if network:
            docker("network", "rm", network, check=False)
        if any(docker("ps", "-aq", "--no-trunc", "--filter", f"id={i}").stdout.strip()
               for i in owned):
            raise RuntimeError("container_cleanup")
        if network and docker("network", "ls", "-q", "--no-trunc",
                              "--filter", f"id={network}").stdout.strip():
            raise RuntimeError("network_cleanup")
        print(json.dumps({"phase": "exact_resources_absent",
                          "published_listeners": False}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--helpers", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--gateway-image", required=True)
    parser.add_argument("--keycloak-image", required=True)
    parser.add_argument("--browser-image", required=True)
    parser.add_argument("--identity-dir", type=Path, required=True)
    args = parser.parse_args()
    if any(not re.fullmatch(r"sha256:[0-9a-f]{64}", image) for image in (args.image, args.gateway_image, args.keycloak_image, args.browser_image)):
        parser.error("an immutable preloaded image ID is required")
    spec = importlib.util.spec_from_file_location("boundary", args.helpers)
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    try:
        run(helpers, args.image, args.gateway_image, args.keycloak_image, args.browser_image, args.identity_dir)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        print(json.dumps({"phase": "studio_boot_slice", "passed": False}))
        raise SystemExit(1) from None
