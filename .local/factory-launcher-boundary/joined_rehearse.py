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
    "HOME": "/tmp", "PYTHON_DOTENV_DISABLED": "1", "PYTHONPATH": "/opt/mozaiks",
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
    "OPENAI_BASE_URL": "http://fixture-gateway:8765/v1",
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


def ready_probe(docker, identity, stage, code):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        state = json.loads(docker("inspect", identity).stdout)[0]["State"]
        if state["Running"] is not True:
            code_value = state.get("ExitCode")
            print(json.dumps({"phase": stage, "result": "container_exited",
                              "exit_code": code_value if type(code_value) is int else None}), flush=True)
            raise RuntimeError(stage)
        result = docker("exec", identity, "python3", "-B", "-c", code, check=False)
        if result.returncode == 0:
            print(json.dumps({"phase": stage, "result": "ready"}), flush=True)
            return
        time.sleep(0.5)
    print(json.dumps({"phase": stage, "result": "readiness_timeout"}), flush=True)
    raise RuntimeError(stage)


GATEWAY_READY = """import json, urllib.request
with urllib.request.urlopen('http://fixture-gateway:8765/fixture/ready', timeout=2) as response:
    assert json.load(response) == {'ready': True, 'synthetic_posts': 0, 'admitted': 0}
"""

DEPENDENCIES = [
    ("mongo_ready", """from pymongo import MongoClient
with MongoClient('mongodb://fixture-mongo:27017', serverSelectionTimeoutMS=1000) as client:
    assert client.admin.command('ping')['ok'] == 1
"""),
    ("keycloak_ready", """import json, urllib.request
issuer = 'http://fixture-keycloak:8080/realms/native-fixture'
with urllib.request.urlopen(issuer + '/.well-known/openid-configuration', timeout=2) as response:
    assert json.load(response)['issuer'] == issuer
"""),
]

LAYOUT_CHECK = """import importlib.util, importlib.metadata, os, sys
from pathlib import Path
assert Path.cwd() == Path('/opt/mozaiks')
assert sys.version_info[:2] >= (3, 11)
assert importlib.metadata.version('ag2') == '1.3.4'
assert str(importlib.util.find_spec('mozaiksai').origin).startswith('/opt/mozaiks/')
assert Path('/opt/mozaiks/factory_app/app').is_dir()
assert os.access('/tmp', os.W_OK)
for suffix in ('.vite', '.vite-temp'):
    assert os.access('/opt/mozaiks/web_shell/node_modules/' + suffix, os.W_OK)
"""

BACKEND_READY = """import urllib.request
with urllib.request.urlopen('http://127.0.0.1:8000/api/shell-config', timeout=2) as response:
    assert response.status == 200
"""

FRONTEND_READY = """import urllib.request
with urllib.request.urlopen('http://127.0.0.1:4187/login', timeout=2) as response:
    assert response.status == 200
"""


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
            input=owner.read_text() if owner else json.dumps({"mode": "local-development", "studio": "http://127.0.0.1:4187"}), text=True, capture_output=True, timeout=70,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
        )
    if result.returncode or json.loads(result.stdout) != {
        "phase": "studio_value_interview", "typed_ack_visible": True,
        "synthetic_posts": 1, "admitted": 1, "oversize_denied": True,
    }:
        try:
            stage = json.loads(result.stdout).get("failed_stage")
        except (ValueError, AttributeError):
            stage = None
        if isinstance(stage, str) and stage in {"driver_setup", "studio_login", "create_page", "app_type_selector",
                                                 "selector_click", "transition_response", "transition_wallet",
                                                 "transition_model", "transition_refused", "transition_other_workflow",
                                                 "value_engine_ready",
                                                 "factory_turn", "gateway_receipt", "oversize"}:
            print(json.dumps({"phase": "studio_value_interview", "failed_stage": stage}), flush=True)
        raise RuntimeError("studio_turn")
    print(result.stdout.strip(), flush=True)


BACKEND_FAILURE_PROBE = """import json
from pathlib import Path

MARKERS = {
    "passive_state": ("passive_start_inspection_failed",),
    "wallet": ("token usage denied in background", "tokenusagedenied", "insufficient token balance"),
    "model_config": ("failed to load base llm config", "selected refinement provider has no configured api key",
                     "selected workflow model is no longer configured"),
    "provider_transport": ("api connection error", "apiconnectionerror", "apitimeouterror",
                            "authenticationerror", "connection refused"),
    "provider_request": ("badrequesterror", "ratelimiterror"),
    "workflow_bootstrap": ("auto-start failed for valueengine", "ag2_network_channel_not_found",
                           "failed to load workflow", "failed to build network"),
    "background_failure": ("background workflow run failed", "live ag2 workflow channel failed",
                           "workflow_background_task_failed"),
}

def classify(log):
    source = log.lower()
    return {label: any(marker in source for marker in markers) for label, markers in MARKERS.items()}

def receipt(path):
    try:
        with path.open("rb") as log:
            log.seek(max(0, path.stat().st_size - 1024 * 1024))
            contents = log.read(1024 * 1024).decode("utf-8", errors="replace")
    except OSError:
        return {"log_available": False, **classify("")}
    return {"log_available": True, **classify(contents)}

if __name__ == "__main__":
    print(json.dumps(receipt(Path("/tmp/logs/mozaiks.log"))))
"""
BACKEND_FAILURE_KEYS = frozenset({
    "log_available", "passive_state", "wallet", "model_config", "provider_transport",
    "provider_request", "workflow_bootstrap", "background_failure",
})


def report_backend_failure(docker, identity):
    try:
        result = docker("exec", identity, "python3", "-B", "-c", BACKEND_FAILURE_PROBE, check=False)
        receipt = json.loads(result.stdout) if result.returncode == 0 else None
        if isinstance(receipt, dict) and receipt.keys() == BACKEND_FAILURE_KEYS and all(
            type(value) is bool for value in receipt.values()
        ):
            print(json.dumps({"phase": "studio_backend_failure", **receipt}), flush=True)
            return
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    print(json.dumps({"phase": "studio_backend_failure", "diagnostic_unavailable": True}), flush=True)


GATEWAY_FAILURE_PROBE = """import json
import urllib.request
with urllib.request.urlopen('http://fixture-gateway:8765/fixture/ready?diagnostics=true', timeout=2) as response:
    print(json.dumps(json.load(response)))
"""


def report_gateway_failure(docker, identity):
    try:
        result = docker("exec", identity, "python3", "-B", "-c", GATEWAY_FAILURE_PROBE, check=False)
        row = json.loads(result.stdout) if result.returncode == 0 else {}
        counts = row["counters"]
        keys = {"arrived", "auth_or_endpoint", "output_bound", "unexpected_tools", "unexpected_fields",
                "unaffordable_or_stopped", "other_refusal"}
        if (counts.keys() == keys and all(type(v) is int and 0 <= v <= 100000 for v in counts.values())
                and all(type(row[k]) is int and 0 <= row[k] <= 100000 for k in ("admitted", "synthetic_posts"))):
            print(json.dumps({"phase": "inert_gateway_counters", "counters": counts,
                              "admitted": row["admitted"], "synthetic_posts": row["synthetic_posts"]}), flush=True)
            return
    except (OSError, ValueError, KeyError, AttributeError, TypeError, subprocess.SubprocessError):
        pass
    print(json.dumps({"phase": "inert_gateway_counters", "diagnostic_unavailable": True}), flush=True)


def api_turn(identity, driver):
    with tempfile.TemporaryDirectory(prefix="fixture-docker-config-") as config:
        result = subprocess.run(
            ["docker", "--config", config, "--host", "unix:///var/run/docker.sock",
             "exec", "-i", identity, "python3", "-B", "-"],
            input=driver.read_text(), text=True, capture_output=True, timeout=45,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
        )
    receipt = json.loads(result.stdout)
    if result.returncode:
        stage = receipt.get("failed_stage")
        status = receipt.get("http_status")
        if isinstance(stage, str) and stage in {
            "gateway_before", "selector_contract", "app_registration", "app_registration_shape",
            "app_registration_scope",
            "greenfield_transition", "transition_workflow", "transition_socket", "transition_chat",
            "value_engine_socket", "value_engine_prompt", "value_engine_ack",
            "gateway_after", "oversize", "oversize_forwarded", "unexpected_transport",
        }:
            reason = receipt.get("reason")
            print(json.dumps({"phase": "studio_value_interview", "failed_stage": stage,
                              "http_status": status if type(status) is int and 100 <= status <= 599 else None,
                              "reason": reason if reason in (
                                  "wallet_balance", "model", "target_state", "validation", "other",
                                  "prerequisites", "workflow_refused", "input_refused", "server_error",
                                  "prompt_mismatch", "no_event", "socket_error", "socket_closed",
                              ) else None,
                              "event_counts": {key: count for key in (
                                  "meta", "ping", "awaiting_reply", "run_complete", "text", "tool",
                                  "error", "other", "submitted",
                              ) if type(count := counters.get(key)) is int and 0 <= count <= 100000}
                              if isinstance(counters := receipt.get("event_counts"), dict) else None}), flush=True)
        raise RuntimeError("studio_api_turn")
    if receipt != {"phase": "studio_value_interview", "startup_prompt_observed": True,
                   "synthetic_posts": 1, "admitted": 1, "oversize_denied": True}:
        raise RuntimeError("studio_api_receipt")
    print(json.dumps(receipt), flush=True)


JOINED_RECEIPT = {
    "phase": "joined_worker_runtime",
    "journal_holds": 5,
    "arrivals": {
        "task_correction": [200, 200, 200], "ScopeProposer": [200],
        "CodingWorker": [200], "denied_retry": [429, 429, 429],
    },
    "inert_forwards": {
        "task_correction": 3, "ScopeProposer": 1, "CodingWorker": 1, "denied_retry": 0,
    },
}


def joined_worker_turn(docker, identity):
    result = docker(
        "exec", identity, "python3", "-B", "/opt/factory-joined/joined_worker_driver.py",
        "/opt/factory-joined/meter", "/tmp/joined-holds.jsonl", check=False,
    )
    if result.returncode:
        raise RuntimeError("joined_worker_exit")
    try:
        receipt = json.loads(result.stdout)
    except (TypeError, ValueError):
        raise RuntimeError("joined_worker_receipt") from None
    if receipt != JOINED_RECEIPT:
        raise RuntimeError("joined_worker_receipt")
    print(json.dumps(JOINED_RECEIPT), flush=True)


STUDIO_COMMAND = ["-k", "5s", "150s", "python3", "-B", "-m", "uvicorn",
                  "mozaiksai.hosts.studio:app", "--host", "127.0.0.1", "--port", "8000", "--no-access-log"]
FRONTEND_COMMAND = """cd /opt/mozaiks/web_shell
npm run dev -- --host 127.0.0.1 --port 4187 --strictPort >/tmp/frontend.log 2>&1
status=$?
printf '%s\n' "$status" >/tmp/frontend-exit
exit "$status"
"""


def launch_browser(docker, studio, browser, identity_dir):
    docker("exec", "-d", studio, "sh", "-c", FRONTEND_COMMAND)
    try:
        ready_probe(docker, studio, "studio_frontend", FRONTEND_READY)
    except RuntimeError:
        exit_code = docker("exec", studio, "cat", "/tmp/frontend-exit", check=False)
        value = exit_code.stdout.strip()
        if exit_code.returncode == 0 and re.fullmatch(r"[0-9]{1,3}", value):
            print(json.dumps({"phase": "studio_frontend", "result": "process_exited",
                              "exit_code": int(value)}), flush=True)
        raise
    docker("start", browser)
    browser_turn(browser, identity_dir / "owner.json" if identity_dir else None)


def private_side_probe(docker, helpers, image, name, label, gateway, owned, networks):
    probe_name = name + "-private"
    network = helpers.object_id(docker(
        "network", "create", "--internal", "--driver", "bridge", "--opt",
        f"{ISOLATED_OPTION}=isolated", "--label", label, probe_name,
    ).stdout.strip())
    networks.append(network)
    info, = json.loads(docker("network", "inspect", network).stdout)
    if not isolated_network(info, network):
        raise RuntimeError("private_probe_network")
    gateway_info, = json.loads(docker("inspect", gateway).stdout)
    address = str(ipaddress.IPv4Address(gateway_info["NetworkSettings"]["Networks"][name]["IPAddress"]))
    identity = helpers.object_id(docker(*container_args(
        image, probe_name, label, "private-probe", "sleep", ["30"], {},
    )).stdout.strip())
    owned.append(identity)
    inspected, = json.loads(docker("inspect", identity).stdout)
    if inspected["Id"] != identity or not helpers.verified_config(inspected, probe_name):
        raise RuntimeError("private_probe_container")
    from preview_boundary import PROVIDER_ENV, PROBE
    if any(entry.partition("=")[0] in PROVIDER_ENV
           for entry in inspected["Config"].get("Env") or ()):
        raise RuntimeError("private_probe_provider_environment")
    docker("start", identity)
    docker("exec", identity, "python3", "-I", "-B", "-c", PROBE, address)
    print(json.dumps({"phase": "private_network_probe", "gateway_denied": True}), flush=True)


def run(helpers, image, gateway_image, keycloak_image, browser_image, identity_dir, api_driver=None, *, joined_profiles=False, joined_runtime=False):
    if joined_runtime and (not joined_profiles or api_driver or identity_dir):
        raise ValueError("joined_runtime_mode")
    runner_without_browser = bool(api_driver or joined_runtime)
    docker, object_id = helpers.docker, helpers.object_id
    data = json.loads(docker("image", "inspect", image).stdout)[0]
    if data["Id"] != image or data["Config"].get("Volumes"):
        raise RuntimeError("image_contract")
    if joined_profiles and (not runner_without_browser or (data["Config"].get("Labels") or {}).get(
        "org.mozaiks.joined-profiles"
    ) != "61e335a0f4a57a2b37f0a7a12e77262a20667a6f"):
        raise RuntimeError("joined_profile_image_contract")
    gateway_data = json.loads(docker("image", "inspect", gateway_image).stdout)[0]
    if gateway_data["Id"] != gateway_image or gateway_data["Config"].get("Volumes"):
        raise RuntimeError("gateway_image_contract")
    name = "factory-studio-" + uuid4().hex
    label = "org.mozaiks.test-boundary=" + name
    owned = []
    networks = []
    try:
        network = object_id(docker("network", "create", "--internal", "--driver", "bridge",
                                   "--opt", f"{ISOLATED_OPTION}=isolated", "--label", label, name).stdout.strip())
        networks.append(network)
        net = json.loads(docker("network", "inspect", network).stdout)[0]
        if not isolated_network(net, network):
            raise RuntimeError("network_boundary")
        realm_path = (identity_dir / "realm.json").resolve(strict=True) if identity_dir else None
        studio_env = STUDIO_ENV
        if identity_dir is None:
            studio_env = {key: value for key, value in STUDIO_ENV.items()
                          if not key.startswith(("KEYCLOAK_", "VITE_OIDC_", "MOZAIKS_OIDC_"))}
            studio_env.update(ENVIRONMENT="development", ENV="development", AUTH_ENABLED="false",
                              AUTH_PROVIDER="none", AUTH_ANON_ACCESS="local", AUTH_ANON_ROLES="admin,user",
                              MOZAIKS_DEFAULT_USER_ID="anonymous")
        studio_command = STUDIO_COMMAND
        if joined_profiles:
            from joined_startup import PROFILE_ENV, startup_command
            studio_env = {**studio_env, **PROFILE_ENV}
            studio_command = startup_command(STUDIO_COMMAND)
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
            ("studio", image, "timeout", studio_command, studio_env,
             ["--workdir", "/opt/mozaiks",
              "--tmpfs", "/opt/mozaiks/web_shell/node_modules/.vite:rw,nosuid,nodev,size=128m,mode=1777",
              "--tmpfs", "/opt/mozaiks/web_shell/node_modules/.vite-temp:rw,nosuid,nodev,size=16m,mode=1777"]),
            ("browser", browser_image, "sleep", ["150"], {"HOME": "/tmp"}, []),
        ]
        for alias, service_image, entry, cmd, env, extra in settings:
            if (alias == "fixture-keycloak" and identity_dir is None) or (alias == "browser" and runner_without_browser):
                continue
            network_mode = f"container:{owned[-1]}" if alias == "browser" else name
            identity = object_id(docker(*container_args(service_image, network_mode, label, alias, entry, cmd, env, extra)).stdout.strip())
            owned.append(identity)
            observed = json.loads(docker("inspect", identity).stdout)[0]
            if alias == "studio" and joined_profiles:
                from joined_startup import verify_container_profile
                verify_container_profile(observed["Config"], studio_command)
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
        active_ids = owned if runner_without_browser else owned[:-1]
        mongo, gateway, *identity_services, studio = active_ids
        for identity in (mongo, gateway, *identity_services):
            docker("start", identity)
        for stage, check in DEPENDENCIES:
            if stage == "keycloak_ready" and identity_dir is None:
                continue
            ready_probe(docker, gateway, stage, check)
        docker("start", studio)
        verify_host_and_outside_denied(docker, studio)
        ready_probe(docker, studio, "fixture_layout", LAYOUT_CHECK)
        ready_probe(docker, studio, "inert_gateway", GATEWAY_READY)
        ready_probe(docker, studio, "studio_backend", BACKEND_READY)
        if joined_runtime:
            joined_worker_turn(docker, studio)
            private_side_probe(docker, helpers, image, name, label, gateway, owned, networks)
        elif api_driver:
            try:
                api_turn(studio, api_driver)
                report_gateway_failure(docker, studio)
            except RuntimeError:
                report_backend_failure(docker, studio)
                report_gateway_failure(docker, studio)
                raise
        else:
            launch_browser(docker, studio, owned[-1], identity_dir)
        docker("kill", "--signal", "KILL", studio)
        if docker("wait", studio).stdout.strip() != "137":
            raise RuntimeError("forced_loss")
        print(json.dumps({"phase": "studio_container_killed"}), flush=True)
    finally:
        # Host-side supervisor, separate from the launcher being killed.
        for identity in reversed(owned):
            docker("rm", "-f", identity, check=False)
        for network in reversed(networks):
            docker("network", "rm", network, check=False)
        if any(docker("ps", "-aq", "--no-trunc", "--filter", f"id={i}").stdout.strip()
               for i in owned):
            raise RuntimeError("container_cleanup")
        if any(docker("network", "ls", "-q", "--no-trunc",
                      "--filter", f"id={network}").stdout.strip() for network in networks):
            raise RuntimeError("network_cleanup")
        print(json.dumps({"phase": "exact_resources_absent",
                          "published_listeners": False}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--helpers", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--gateway-image", required=True)
    parser.add_argument("--keycloak-image")
    parser.add_argument("--browser-image", required=True)
    parser.add_argument("--identity-dir", type=Path)
    parser.add_argument("--local-development", action="store_true")
    parser.add_argument("--api-driver", type=Path)
    parser.add_argument("--joined-profiles", action="store_true")
    parser.add_argument("--joined-runtime", action="store_true")
    args = parser.parse_args()
    if args.api_driver and not args.local_development:
        parser.error("the API fixture requires isolated local development")
    if args.local_development == bool(args.identity_dir or args.keycloak_image):
        parser.error("select local-development or supply both synthetic identity inputs")
    if not args.local_development and (not args.identity_dir or not args.keycloak_image):
        parser.error("both synthetic identity inputs are required")
    if any(image is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", image) for image in (args.image, args.gateway_image, args.keycloak_image, args.browser_image)):
        parser.error("an immutable preloaded image ID is required")
    spec = importlib.util.spec_from_file_location("boundary", args.helpers)
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    try:
        run(helpers, args.image, args.gateway_image, args.keycloak_image, args.browser_image, args.identity_dir, args.api_driver,
            joined_profiles=args.joined_profiles, joined_runtime=args.joined_runtime)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        print(json.dumps({"phase": "studio_boot_slice", "passed": False}))
        raise SystemExit(1) from None

