"""Docker-side assertions for an exact preview owned by the saved-app fixture."""
import ipaddress
import json
import re

PROVIDER_ENV = {
    "LLM_PRIMARY_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY", "AZURE_OPENAI_API_KEY", "OPENAI_BASE_URL",
    "LLM_PRIMARY_BASE_URL", "MOZAIKS_LLM_CONFIG_SKIP_MONGO",
}
PROBE = """
import socket
import sys

for address in ("fixture-gateway", sys.argv[1]):
    try:
        with socket.create_connection((address, 8765), timeout=2):
            raise SystemExit(1)
    except (socket.gaierror, ConnectionRefusedError, TimeoutError):
        continue
    except OSError as error:
        if error.errno not in (101, 113):
            raise
"""


def assert_preview_boundary(docker, preview_id, network_id, gateway_ip):
    if any(not re.fullmatch(r"[a-f0-9]{64}", item) for item in (preview_id, network_id)):
        raise ValueError("preview_boundary_requires_exact_ids")
    gateway_ip = str(ipaddress.IPv4Address(gateway_ip))
    preview, = json.loads(docker("inspect", preview_id).stdout)
    if preview["Id"] != preview_id or not preview["State"]["Running"]:
        raise RuntimeError("preview_boundary_not_running")
    for assignment in preview["Config"].get("Env") or ():
        name, _, value = assignment.partition("=")
        if value and (name in PROVIDER_ENV or "factory-inert-fixture" in value or
                      "fixture-gateway" in value):
            raise RuntimeError("preview_provider_configuration")
    mode = preview["HostConfig"]["NetworkMode"]
    networks = preview["NetworkSettings"]["Networks"]
    if mode == "host" or mode.startswith("container:") or any(
        entry["NetworkID"] == network_id for entry in networks.values()
    ):
        raise RuntimeError("preview_gateway_network")
    docker("exec", preview_id, "python3", "-I", "-B", "-c", PROBE, gateway_ip)
    print(json.dumps({"phase": "preview_provider_boundary", "credentials_absent": True,
                      "gateway_denied": True}), flush=True)


def assert_preview_absent(docker, preview_id):
    if not re.fullmatch(r"[a-f0-9]{64}", preview_id):
        raise ValueError("preview_cleanup_requires_exact_id")
    if docker("ps", "-aq", "--no-trunc", "--filter", f"id={preview_id}").stdout.strip():
        raise RuntimeError("preview_residual_container")
