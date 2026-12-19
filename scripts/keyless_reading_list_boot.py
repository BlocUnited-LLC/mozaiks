"""Boot an unchanged synthetic Reading List export on an owned internal network.

This helper runs only when its caller explicitly invokes ``boot_export``. It
never supplies provider credentials, publishes a port, exports user records,
or treats this keyless boot check as a signed-in browser journey.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from mozaiksai.core.adapters.local_docker_cli import _docker_cli_env, _docker_prefix

OWNER_LABEL = "io.mozaiks.reading-list-acceptance"
PARENT_LABEL = "io.mozaiks.community-acceptance"
SOURCE_LABEL = "org.mozaiks.source-revision"
_SHA = re.compile(r"[0-9a-f]{40}")
_ID = re.compile(r"[0-9a-f]{64}")
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_PROVIDER_KEYS = {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "LLM_PRIMARY_API_KEY"}
PINNED_BUILD_CONTEXT = (
    "python:3.13-slim=docker-image://public.ecr.aws/docker/library/python"
    "@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
)


class BootExportError(RuntimeError):
    """A refused or failed boot, with the cleanup result available to the caller."""

    def __init__(self, message: str, receipt: dict[str, Any] | None = None):
        super().__init__(message)
        self.receipt = receipt or {}


class _Docker:
    def __enter__(self) -> _Docker:
        self.config = tempfile.TemporaryDirectory(prefix="reading-list-docker-")
        return self

    def __exit__(self, *_args: Any) -> None:
        self.config.cleanup()

    def run(self, *args: str, timeout: int = 30) -> str:
        result = subprocess.run(
            [*_docker_prefix(self.config.name), *args], env=_docker_cli_env(),
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        if result.returncode:
            raise BootExportError(f"Docker {args[0]} failed (exit {result.returncode})")
        return result.stdout.strip()

    def inspect(self, kind: str, ref: str, *, missing: bool = False) -> dict[str, Any] | None:
        result = subprocess.run(
            [*_docker_prefix(self.config.name), kind, "inspect", ref], env=_docker_cli_env(),
            capture_output=True, text=True, timeout=15, check=False,
        )
        if result.returncode:
            absent = rf"no such (?:image|container|network|object)|network {re.escape(ref)} not found"
            if missing and re.search(absent, result.stderr, re.I):
                return None
            raise BootExportError(f"Cannot verify Docker {kind} identity")
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise BootExportError(f"Invalid Docker {kind} inspection")
        return rows[0]


def _hashes(root: Path) -> dict[str, str]:
    result = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise BootExportError("Export contains a symbolic link")
        if path.is_file():
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        elif not path.is_dir():
            raise BootExportError("Export contains a special file")
    return result


def _validate_export(root: Path, source_sha: str, hashes: dict[str, str], state: dict[str, Any]) -> None:
    from mozaiksai.core.runtime.app.provenance import read_bundle_runtime

    if not _SHA.fullmatch(source_sha) or not root.is_dir() or root.is_symlink():
        raise BootExportError("An exact source SHA and regular export directory are required")
    for path, digest in hashes.items():
        relative = PurePosixPath(path)
        if (relative.is_absolute() or ".." in relative.parts or "\\" in path
                or relative.as_posix() != path or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise BootExportError("Invalid canonical file hash entry")
    if not hashes or _hashes(root) != hashes:
        raise BootExportError("Export bytes differ from the canonical artifact")
    runtime = read_bundle_runtime({
        key: (root / key).read_text(encoding="utf-8") for key in ("requirements.txt", "provenance.yaml")
    })
    if runtime.source != "pinned" or runtime.revision != source_sha:
        raise BootExportError("Export must retain the exact public runtime archive pin")
    manifests = [name for name in ("app.json", "app/app.json") if name in hashes]
    if len(manifests) != 1 or "Dockerfile" not in hashes:
        raise BootExportError("Expected one app manifest and the rendered Dockerfile")
    manifest = json.loads((root / manifests[0]).read_text(encoding="utf-8"))
    if manifest.get("appId") != state["app_id"] or manifest.get("authRequired") is not True:
        raise BootExportError("Export must be the authenticated Reading List artifact")


def _state(state: dict[str, Any]) -> tuple[str, dict[str, str], dict[str, str]]:
    run_id = state.get("run_id", "")
    containers = state.get("containers")
    if (state.get("status") != "ready" or not isinstance(run_id, str) or not _NAME.fullmatch(run_id)
            or state.get("app_id") != "reading-list-keyless" or not isinstance(containers, dict)
            or set(containers) != {"mongo", "identity"}
            or any(not isinstance(value, str) or not _ID.fullmatch(value) for value in containers.values())
            or len(set(containers.values())) != 2):
        raise BootExportError("A ready, owned Reading List environment is required")
    issuer = urlsplit(state.get("auth_issuer", ""))
    if (issuer.scheme != "http" or issuer.hostname != "127.0.0.1" or not issuer.port
            or issuer.path != "/realms/common-ground" or issuer.username or issuer.password
            or issuer.query or issuer.fragment):
        raise BootExportError("Expected the synthetic loopback identity issuer")
    database = state.get("runtime_database")
    audience = state.get("audience")
    if not isinstance(database, str) or not _NAME.fullmatch(database) or audience != "common-ground-api":
        raise BootExportError("Expected the explicit owned runtime database and synthetic audience")
    values = {
        "PYTHON_DOTENV_DISABLED": "1", "ENV": "local", "AUTH_ENABLED": "true", "AUTH_PROVIDER": "jwt",
        "AUTH_AUDIENCE": audience, "AUTH_ISSUER": state["auth_issuer"],
        "AUTH_JWKS_URL": f"http://identity:8080{issuer.path}/protocol/openid-connect/certs",
        "AUTH_SCOPES_CLAIM": "scope", "AUTH_ROLES_CLAIM": "roles",
        "AUTH_ACCESS_TOKEN_TYPE_CLAIM": "typ", "AUTH_ACCESS_TOKEN_TYPE_VALUE": "Bearer",
        "MOZAIKS_OIDC_AUTHORITY": state["auth_issuer"],
        "MOZAIKS_OIDC_DISCOVERY_URL": f"http://identity:8080{issuer.path}/.well-known/openid-configuration",
        "VITE_OIDC_AUTHORITY": state["auth_issuer"], "VITE_OIDC_CLIENT_ID": "common-ground",
        "MONGO_URI": "mongodb://mongo:27017/?serverSelectionTimeoutMS=5000",
        "MOZAIKS_APP_DATABASE_NAME": database, "MOZAIKS_DATABASE_STARTUP_POLICY": "required",
        "RATE_LIMIT_ENABLED": "true", "RATE_LIMIT_REQUESTS_PER_MINUTE": "600",
    }
    data_database = state.get("runtime_data_database")
    if data_database is not None:
        if not isinstance(data_database, str) or not _NAME.fullmatch(data_database):
            raise BootExportError("Invalid owned app-data database name")
        values["MOZAIKS_APP_DATA_DATABASE_NAME"] = data_database
    return run_id, containers, values


def _labels(info: dict[str, Any], kind: str) -> dict[str, str]:
    return (info.get("Config", {}).get("Labels") if kind != "network" else info.get("Labels")) or {}


def _owned(info: dict[str, Any] | None, kind: str, owner: str, source: str) -> dict[str, Any]:
    if not info or _labels(info, kind).get(OWNER_LABEL) != owner or _labels(info, kind).get(SOURCE_LABEL) != source:
        raise BootExportError(f"{kind} ownership/source changed; refusing use or cleanup")
    return info


def _parent(docker: _Docker, cid: str, run_id: str) -> dict[str, Any]:
    info = docker.inspect("container", cid)
    if not info or info.get("Id") != cid or _labels(info, "container").get(PARENT_LABEL) != run_id:
        raise BootExportError("Parent container identity/ownership changed")
    return info


def _origin(docker: _Docker, cid: str, network: str, network_id: str, image_id: str, owner: str, source: str) -> str:
    container = _owned(docker.inspect("container", cid), "container", owner, source)
    net = _owned(docker.inspect("network", network_id), "network", owner, source)
    attached = container.get("NetworkSettings", {}).get("Networks", {})
    if (container.get("Id") != cid or container.get("Image") != image_id
            or not container.get("State", {}).get("Running")
            or container.get("HostConfig", {}).get("PortBindings")
            or any(container.get("NetworkSettings", {}).get("Ports", {}).values())
            or net.get("Id") != network_id or net.get("Internal") is not True
            or net.get("Driver") != "bridge" or set(attached) != {network}
            or attached[network].get("NetworkID") != network_id):
        raise BootExportError("Boot container must run solely on its owned internal bridge")
    address = ipaddress.ip_address(attached[network].get("IPAddress", ""))
    subnets = [ipaddress.ip_network(item["Subnet"]) for item in net.get("IPAM", {}).get("Config", []) if item.get("Subnet")]
    if (address.version != 4 or not address.is_private or address.is_loopback
            or not any(subnet.version == 4 and subnet.is_private and address in subnet for subnet in subnets)):
        raise BootExportError("Cannot verify internal container reachability")
    return f"http://{address}:8000"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _http(url: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
    body = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data=body, headers={"Content-Type": "application/json"} if body else {})
    try:
        response = build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=3)
    except HTTPError as error:
        return error.code, None
    with response:
        return response.status, json.load(response)


_HASH_PROGRAM = """import hashlib,json,pathlib,sys
root=pathlib.Path('/app')
expected=json.loads(sys.argv[1])
result={}
for name in expected:
 p=root/name
 if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(root): raise SystemExit(2)
 result[name]=hashlib.sha256(p.read_bytes()).hexdigest()
print(json.dumps(result,sort_keys=True))
"""


def boot_export(export_root: Path, *, source_sha: str, canonical_hashes: dict[str, str],
                state: dict[str, Any], evidence: Path) -> dict[str, Any]:
    """Build/boot the unchanged export; raise with a receipt unless all cleanup is verified."""
    evidence.mkdir(parents=True, exist_ok=True)
    receipt_file = evidence / "boot-export.json"
    if receipt_file.exists():
        raise BootExportError("Use a fresh boot evidence directory")
    owner = uuid4().hex
    prefix = f"mozaiks-reading-list-boot-{owner}"
    names = {"image": f"mozaiks-reading-list-boot:{owner}", "network": prefix, "container": prefix}
    result: dict[str, Any] = {
        "status": "failed", "source_sha": source_sha, "owner": owner, "resources": {"names": names},
        "provider_calls": 0, "signed_in_browser": "not_run", "persisted_records": "not_checked",
        "build_context": PINNED_BUILD_CONTEXT,
        "cleanup": {"verified": False, "errors": [], "pending_mutations": []},
    }
    attempts: set[str] = set()
    attachments: set[str] = set()
    pending: set[str] = set()
    run_error: str | None = None
    image_id = network_id = cid = None

    def write() -> None:
        temporary = receipt_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        temporary.replace(receipt_file)

    try:
        run_id, parents, environment = _state(state)
        _validate_export(export_root, source_sha, canonical_hashes, state)
        with _Docker() as docker:
            def mutate(step: str, *args: str, timeout: int = 30) -> str:
                pending.add(step)
                result["cleanup"]["pending_mutations"] = sorted(pending)
                write()
                output = docker.run(*args, timeout=timeout)
                pending.remove(step)
                result["cleanup"]["pending_mutations"] = sorted(pending)
                write()
                return output

            try:
                for kind, name in names.items():
                    if docker.inspect(kind, name, missing=True) is not None:
                        raise BootExportError("A boot resource name already exists")
                for parent in parents.values():
                    _parent(docker, parent, run_id)
                labels = ["--label", f"{OWNER_LABEL}={owner}", "--label", f"{SOURCE_LABEL}={source_sha}"]
                attempts.add("image")
                mutate("build", "build", "--pull=false", "--build-context", PINNED_BUILD_CONTEXT,
                       *labels, "--tag", names["image"], str(export_root), timeout=600)
                image = _owned(docker.inspect("image", names["image"]), "image", owner, source_sha)
                image_id = image.get("Id")
                config = image.get("Config", {})
                if (not isinstance(image_id, str) or not _IMAGE.fullmatch(image_id)
                        or config.get("WorkingDir") != "/app" or config.get("User") != "10001:10001"
                        or config.get("Cmd") != ["mozaiks", "serve", ".", "--host", "platform", "--listen", "0.0.0.0", "--port", "8000"]
                        or any((item.partition("=")[0] in _PROVIDER_KEYS
                                or item.partition("=")[0].endswith(("_API_KEY", "_ACCESS_TOKEN")))
                               and item.partition("=")[2] for item in config.get("Env", []))):
                    raise BootExportError("Built image is not the expected keyless generated platform image")
                result["resources"]["image_id"] = image_id
                attempts.add("network")
                network_id = mutate("network_create", "network", "create", "--driver", "bridge", "--internal", *labels, names["network"])
                net = _owned(docker.inspect("network", network_id), "network", owner, source_sha)
                if not _ID.fullmatch(network_id) or net.get("Id") != network_id or net.get("Internal") is not True:
                    raise BootExportError("Created network identity is invalid")
                result["resources"]["network_id"] = network_id
                for alias, parent in parents.items():
                    _parent(docker, parent, run_id)
                    attachments.add(parent)
                    mutate(f"connect_{alias}", "network", "connect", "--alias", alias, network_id, parent)
                attempts.add("container")
                env_args = [part for key, value in sorted(environment.items()) for part in ("--env", f"{key}={value}")]
                cid = mutate("container_create", "create", "--pull=never", "--name", names["container"], *labels,
                             "--network", network_id, "--pids-limit", "256", "--memory", "1g", "--cpus", "2",
                             *env_args, image_id)
                if not _ID.fullmatch(cid):
                    raise BootExportError("Created container identity is invalid")
                result["resources"]["container_id"] = cid
                mutate("container_start", "start", cid)
                deadline = time.monotonic() + 90
                while True:
                    origin = _origin(docker, cid, names["network"], network_id, image_id, owner, source_sha)
                    try:
                        status, body = _http(origin + "/api/health/ready")
                        if status == 200 and isinstance(body, dict) and body.get("status") == "ready":
                            break
                    except (OSError, ValueError):
                        pass
                    if time.monotonic() >= deadline:
                        raise BootExportError("Exported app did not become ready within 90 seconds")
                    time.sleep(0.2)
                result["ready"] = True
                origin = _origin(docker, cid, names["network"], network_id, image_id, owner, source_sha)
                status, _ = _http(origin + "/api/modules/books/list_books", {"params": {}})
                result["unauthenticated_book_status"] = status
                if status not in (401, 403):
                    raise BootExportError("Exported app did not enforce sign-in for book data")
                _origin(docker, cid, names["network"], network_id, image_id, owner, source_sha)
                observed = json.loads(docker.run("exec", cid, "python", "-I", "-c", _HASH_PROGRAM, json.dumps(canonical_hashes)))
                if observed != canonical_hashes or _hashes(export_root) != canonical_hashes:
                    raise BootExportError("Canonical export/image bytes changed")
                result["canonical_hashes_verified"] = True
                result["artifact_hashes"] = canonical_hashes
                result["status"] = "passed"
            except Exception as error:
                run_error = f"{type(error).__name__}: {error}"
            finally:
                errors = result["cleanup"]["errors"]
                if "container" in attempts:
                    try:
                        info = docker.inspect("container", cid or names["container"], missing=True)
                        if info is not None:
                            info = _owned(info, "container", owner, source_sha)
                            docker.run("rm", "--force", info["Id"])
                            if docker.inspect("container", info["Id"], missing=True) is not None:
                                raise BootExportError("Boot container remains")
                    except Exception as error:
                        errors.append(f"container: {type(error).__name__}")
                if "network" in attempts:
                    for parent in sorted(attachments):
                        try:
                            net = docker.inspect("network", network_id or names["network"], missing=True)
                            if net is None:
                                continue
                            net = _owned(net, "network", owner, source_sha)
                            info = _parent(docker, parent, run_id)
                            attached = info.get("NetworkSettings", {}).get("Networks", {}).get(names["network"])
                            if attached:
                                if attached.get("NetworkID") != net["Id"]:
                                    raise BootExportError("Parent network identity changed")
                                docker.run("network", "disconnect", net["Id"], parent)
                                if names["network"] in _parent(docker, parent, run_id).get("NetworkSettings", {}).get("Networks", {}):
                                    raise BootExportError("Parent container remains attached")
                        except Exception as error:
                            errors.append(f"disconnect: {type(error).__name__}")
                    try:
                        net = docker.inspect("network", network_id or names["network"], missing=True)
                        if net is not None:
                            net = _owned(net, "network", owner, source_sha)
                            if net.get("Containers"):
                                raise BootExportError("Network still has endpoints; refusing removal")
                            docker.run("network", "rm", net["Id"])
                            if docker.inspect("network", net["Id"], missing=True) is not None:
                                raise BootExportError("Boot network remains")
                    except Exception as error:
                        errors.append(f"network: {type(error).__name__}")
                if "image" in attempts:
                    try:
                        image = docker.inspect("image", image_id or names["image"], missing=True)
                        if image is not None:
                            image = _owned(image, "image", owner, source_sha)
                            if set(image.get("RepoTags") or []) - {names["image"]}:
                                raise BootExportError("Image acquired another tag; refusing removal")
                            docker.run("image", "rm", image["Id"])
                            if docker.inspect("image", image["Id"], missing=True) is not None:
                                raise BootExportError("Boot image remains")
                    except Exception as error:
                        errors.append(f"image: {type(error).__name__}")
                result["cleanup"]["pending_mutations"] = sorted(pending)
                result["cleanup"]["verified"] = not errors and not pending
    except Exception as error:
        run_error = f"{type(error).__name__}: {error}"
        if not attempts:
            result["cleanup"]["verified"] = True
    if run_error:
        result["error"] = run_error
    if run_error or not result["cleanup"]["verified"]:
        result["status"] = "failed"
    write()
    if result["status"] != "passed":
        raise BootExportError("Export boot failed; inspect boot-export.json", result)
    return result
