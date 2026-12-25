"""Own a disposable local Mongo, Keycloak and real platform host for acceptance.

Run with the Python environment containing Mozaiks dependencies. No dotenv file
is loaded. The foreground owner must stay running until ``stop`` is requested.
Synthetic realm credentials are fixtures; never use this realm in deployment.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen
from uuid import uuid4

WORKSPACE = Path(__file__).resolve().parents[1]
REPO = WORKSPACE.parents[2]
EVIDENCE_ROOT = REPO / ".local/evidence/community-env"
LABEL = "io.mozaiks.community-acceptance"
IMAGES = {"mongo": "mongo:7", "identity": "quay.io/keycloak/keycloak:26.0"}
NATIVE_CALLBACK = "org.mozaiks.examples.commonground:/auth/callback"
NATIVE_ORIGIN = "https://localhost"
OS_ENV_KEYS = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA", "LANG"}


def write_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def docker(*args: str) -> str:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed; no existing containers will be adopted.")
    return result.stdout.strip()


def free_port(port: int) -> None:
    with socket.socket() as sock:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", port))


def wait_http(url: str, *, process: subprocess.Popen | None = None, timeout: int = 120,
              parse_json: bool = True) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError("Owned process exited; inspect its private log.")
        try:
            with urlopen(url, timeout=2) as response:
                return json.load(response) if parse_json else {"status": response.status}
        except (URLError, TimeoutError, ConnectionError):
            time.sleep(0.5)
    raise RuntimeError(f"Local service did not become ready within {timeout}s: {url}")


def workspace_path(args: argparse.Namespace) -> Path:
    workspace = Path(getattr(args, "workspace", None) or WORKSPACE).resolve(strict=True)
    if not (workspace / "app/app.json").is_file():
        raise RuntimeError("Acceptance requires a workspace containing app/app.json.")
    return workspace


def clean_environment(inherited: dict[str, str], values: dict[str, str]) -> dict[str, str]:
    """Keep OS launch essentials, then apply the driver's explicit configuration."""
    return {**{key: value for key, value in inherited.items() if key.upper() in OS_ENV_KEYS}, **values}


def environment(args: argparse.Namespace, evidence: Path) -> tuple[dict, dict]:
    workspace = workspace_path(args)
    web = f"http://127.0.0.1:{args.web_port}"
    api = f"http://127.0.0.1:{args.api_port}"
    issuer = f"http://127.0.0.1:{args.oidc_port}/realms/common-ground"
    frontend = {
        "PLATFORM_PATH": str(workspace / "app"),
        "MOZAIKS_APP_WORKSPACE_PATH": str(workspace),
        "MOZAIKS_HOST": "platform",
        "MOZAIKS_BACKEND_URL": api,
        "VITE_API_URL": api,
        "VITE_OIDC_AUTHORITY": issuer,
        "VITE_OIDC_DISCOVERY_URL": f"{issuer}/.well-known/openid-configuration",
        "VITE_OIDC_CLIENT_ID": "common-ground",
        "VITE_OIDC_REDIRECT_URI": f"{web}/auth/callback",
        "VITE_OIDC_SCOPE": "openid profile email user_posts.read user_posts.create user_posts.react",
    }
    runtime = {
        **frontend,
        "PYTHONPATH": str(REPO),
        "PYTHON_DOTENV_DISABLED": "1",
        "PYTHONUNBUFFERED": "1",
        "ENV": "local",
        "MONGO_URI": f"mongodb://127.0.0.1:{args.mongo_port}/?serverSelectionTimeoutMS=5000",
        "MOZAIKS_APP_DATABASE_NAME": "common_ground_acceptance",
        "MOZAIKS_DATABASE_STARTUP_POLICY": "required",
        "AUTH_ENABLED": "true",
        "AUTH_PROVIDER": "jwt",
        "AUTH_AUDIENCE": "common-ground-api",
        "AUTH_ISSUER": issuer,
        "AUTH_JWKS_URL": f"{issuer}/protocol/openid-connect/certs",
        "MOZAIKS_OIDC_AUTHORITY": issuer,
        "MOZAIKS_OIDC_DISCOVERY_URL": f"{issuer}/.well-known/openid-configuration",
        "AUTH_SCOPES_CLAIM": "scope",
        "AUTH_ROLES_CLAIM": "roles",
        "AUTH_ACCESS_TOKEN_TYPE_CLAIM": "typ",
        "AUTH_ACCESS_TOKEN_TYPE_VALUE": "Bearer",
        "FRONTEND_URL": web,
        "REACT_DEV_ORIGIN": web,
        "ADDITIONAL_CORS_ORIGINS": args.client_origin or "",
        # Both browser members share one loopback IP; this is not a load test.
        "RATE_LIMIT_ENABLED": "true",
        "RATE_LIMIT_REQUESTS_PER_MINUTE": "600",
        "LOGS_BASE_DIR": str(evidence / "runtime-logs"),
        "MOZAIKS_GENERATED_ARTIFACTS_PATH": str(evidence / "generated"),
        "AG2_RUNTIME_LOG_FILE": str(evidence / "ag2-runtime.log"),
    }
    if args.native_callback:
        runtime["MOZAIKS_ANDROID_OIDC_CLIENT_ID"] = "common-ground-android"
        runtime["MOZAIKS_ANDROID_OIDC_REDIRECT_URI"] = args.native_callback
    return frontend, runtime


@contextmanager
def frontend_preview(state: dict, evidence: Path, child_env: dict[str, str]) -> Iterator[dict[str, Any]]:
    """Build the active workspace and own its preview for an in-process exercise."""
    from scripts.generated_ui_acceptance import bundle_digest

    if state.get("status") != "ready":
        raise RuntimeError("Frontend acceptance requires the ready owned backend.")
    app_root = Path(state["app_root"]).resolve(strict=True)
    frontend = state["frontend_env"]
    if (Path(frontend["PLATFORM_PATH"]).resolve(strict=True) != app_root
            or Path(frontend["MOZAIKS_APP_WORKSPACE_PATH"]).resolve(strict=True) / "app" != app_root):
        raise RuntimeError("Frontend workspace differs from the running app.")
    url = urlsplit(state["base_url"])
    if (url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port
            or url.username or url.password or url.path or url.query or url.fragment):
        raise RuntimeError("Frontend preview requires the owned loopback origin.")
    shell = REPO / "web_shell"
    # Vite explicitly loads these files independently of the child environment.
    for root in (REPO, shell):
        if any((root / name).exists() for name in (".env", ".env.local", ".env.production", ".env.production.local")):
            raise RuntimeError("Frontend acceptance requires a checkout without Vite dotenv files.")
    dist = evidence.resolve(strict=True) / "frontend-dist"
    if dist.exists():
        raise RuntimeError("Frontend acceptance requires a new build output directory.")
    free_port(url.port)
    env = clean_environment(child_env, frontend)
    before = bundle_digest(app_root)
    if before != state.get("bundle_sha256"):
        raise RuntimeError("App bundle differs from the owned backend launch inputs.")
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    node = shutil.which("node")
    if not npm or not node:
        raise RuntimeError("Frontend acceptance requires npm and Node.js.")
    with (evidence / "frontend-build.log").open("wb") as log:
        subprocess.run([npm, "run", "build", "--", "--outDir", str(dist)], cwd=shell,
                       env=env, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=300)
    if not (dist / "index.html").is_file():
        raise RuntimeError("Frontend build did not emit index.html in its owned output.")
    if bundle_digest(app_root) != before:
        raise RuntimeError("App bundle changed during the frontend build.")
    with (evidence / "preview.log").open("wb") as log:
        process = subprocess.Popen(
            [node, "node_modules/vite/bin/vite.js", "preview", "--host", "127.0.0.1",
             "--port", str(url.port), "--strictPort", "--outDir", str(dist)],
            cwd=shell, env=env, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            wait_http(state["base_url"], process=process, timeout=30, parse_json=False)
            yield {"process": process, "dist_path": dist, "env": env, "bundle_sha256": before}
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)


async def host(args: argparse.Namespace) -> None:
    # The parent sets the complete process environment before this import.
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(
        "mozaiksai.hosts.platform:app", host="127.0.0.1", port=args.api_port,
        lifespan="on", access_log=False,
    ))

    async def watch_stop() -> None:
        while not args.evidence_dir.joinpath("host-stop").exists():
            await asyncio.sleep(0.2)
        server.should_exit = True

    watcher = asyncio.create_task(watch_stop())
    try:
        await server.serve()
    finally:
        watcher.cancel()
    if not server.started:
        raise RuntimeError("Platform startup did not complete.")


def run(args: argparse.Namespace, evidence: Path,
        exercise: Callable[[dict, subprocess.Popen, dict[str, str]], Any] | None = None, *,
        host_driver: Path | None = None) -> Any:
    workspace = workspace_path(args)
    manifest = json.loads((workspace / "app/app.json").read_text(encoding="utf-8"))
    app_id = manifest.get("appId") or manifest.get("app_id")
    if not isinstance(app_id, str) or not app_id.strip():
        raise RuntimeError("Acceptance workspace has no app identity.")
    identity_realm = getattr(args, "identity_realm", None)
    realm_path = Path(identity_realm) if identity_realm is not None else WORKSPACE / "tests/identity-realm.json"
    realm = json.loads(realm_path.resolve(strict=True).read_text(encoding="utf-8"))
    if (realm.get("realm") != "common-ground" or len(realm.get("clients", [])) != 1
            or realm["clients"][0].get("clientId") != "common-ground"):
        raise RuntimeError("Acceptance requires an explicit common-ground synthetic identity fixture.")
    for port in (args.mongo_port, args.oidc_port, args.api_port, args.web_port):
        free_port(port)
    images = {key: json.loads(docker("image", "inspect", name))[0]["Id"] for key, name in IMAGES.items()}
    run_id = "community-" + uuid4().hex[:12]
    for kind in IMAGES:
        if docker("ps", "-aq", "--filter", f"name=^/{run_id}-{kind}$"):
            raise RuntimeError("Owned container name already exists.")
    evidence.mkdir(parents=True, exist_ok=False)
    frontend, runtime = environment(args, evidence)
    if identity_realm is not None:
        scopes = " ".join(dict.fromkeys(["openid", *realm["clients"][0]["defaultClientScopes"]]))
        frontend["VITE_OIDC_SCOPE"] = runtime["VITE_OIDC_SCOPE"] = scopes
    web = f"http://127.0.0.1:{args.web_port}"
    realm["clients"][0]["redirectUris"] = [frontend["VITE_OIDC_REDIRECT_URI"]]
    realm["clients"][0]["webOrigins"] = [web]
    realm["clients"][0]["attributes"]["post.logout.redirect.uris"] = f"{web}/*"
    identity_mapper = next(mapper for mapper in realm["clients"][0]["protocolMappers"]
                           if mapper["config"].get("claim.name") == "app_id")
    identity_mapper["config"]["claim.value"] = app_id
    if args.native_callback:
        native = deepcopy(realm["clients"][0])
        native.update(
            clientId="common-ground-android", name="Common Ground local Android",
            redirectUris=[args.native_callback], webOrigins=[args.client_origin],
        )
        native["attributes"]["post.logout.redirect.uris"] = args.native_callback
        realm["clients"].append(native)
    write_json(evidence / "identity-realm.json", realm)
    write_json(evidence / "frontend-env.json", frontend)
    write_json(evidence / "runtime-env.json", runtime)
    source = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    dirty = subprocess.check_output(["git", "status", "--porcelain"], cwd=REPO, text=True).splitlines()
    state = {
        "status": "starting", "run_id": run_id, "source_sha": source, "source_changes": dirty,
        "workspace": str(workspace), "app_root": str(workspace / "app"), "app_id": app_id,
        "base_url": web, "api_url": frontend["VITE_API_URL"],
        "auth_issuer": frontend["VITE_OIDC_AUTHORITY"],
        "client_id": "common-ground", "audience": "common-ground-api",
        "native_callback": args.native_callback, "client_origin": args.client_origin or web,
        "users": [{"username": user["username"], "password": user["credentials"][0]["value"]} for user in realm["users"]],
        "frontend_env": frontend, "images": images, "containers": {}, "api_generation": 0,
        "python": sys.executable, "ag2_version": version("ag2"), "owner_pid": os.getpid(),
        "started_at": datetime.now(UTC).isoformat(),
        "rate_limit_note": "600 RPM per loopback client for acceptance; limiting remains enabled; not load qualification.",
    }
    if exercise is not None:
        from scripts.generated_ui_acceptance import bundle_digest

        # Capture before process startup; a later frontend build must not bind
        # new bytes to Python modules already imported by this backend.
        state["bundle_sha256"] = bundle_digest(workspace / "app")
    path = evidence / "environment.json"
    write_json(path, state)
    containers: dict[str, str] = {}
    process: subprocess.Popen | None = None
    outcome = "stopped"
    # Deliberately omit inherited application, provider, proxy and secret env.
    child_env = clean_environment(dict(os.environ), runtime)

    def stop_host() -> None:
        if process is not None and process.poll() is None:
            (evidence / "host-stop").touch()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
                state["forced_api_stop"] = True

    def start_host() -> subprocess.Popen:
        (evidence / "host-stop").unlink(missing_ok=True)
        state["api_generation"] += 1
        with (evidence / f"api-{state['api_generation']}.log").open("wb") as log:
            return subprocess.Popen(
                [sys.executable, str((host_driver or Path(__file__)).resolve()), "_host", "--evidence-dir", str(evidence), "--api-port", str(args.api_port)],
                cwd=REPO, env=child_env, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )

    try:
        # Record ownership before starting: a failed port bind must not leave
        # an untracked created container behind.
        containers["mongo"] = docker("create", "--pull=never", "--name", f"{run_id}-mongo", "--label", f"{LABEL}={run_id}", "-p", f"127.0.0.1:{args.mongo_port}:27017", IMAGES["mongo"])
        state["containers"] = dict(containers)
        write_json(path, state)
        docker("start", containers["mongo"])
        containers["identity"] = docker(
            "create", "--pull=never", "--name", f"{run_id}-identity", "--label", f"{LABEL}={run_id}",
            "-p", f"127.0.0.1:{args.oidc_port}:8080", "--mount",
            f"type=bind,source={evidence / 'identity-realm.json'},target=/opt/keycloak/data/import/common-ground.json,readonly",
            IMAGES["identity"], "start-dev", "--import-realm", "--hostname", f"http://127.0.0.1:{args.oidc_port}",
        )
        state["containers"] = dict(containers)
        write_json(path, state)
        docker("start", containers["identity"])
        wait_http(frontend["VITE_OIDC_DISCOVERY_URL"])
        process = start_host()
        state["api_pid"] = process.pid
        state["readiness"] = wait_http(f"{state['api_url']}/api/health/ready", process=process)
        state["status"] = "ready"
        write_json(path, state)
        print(json.dumps({"status": "ready", "environment_file": str(path), "base_url": web, "api_url": state["api_url"]}), flush=True)
        if exercise is not None:
            return exercise(state, process, child_env)
        while True:
            if process.poll() is not None:
                raise RuntimeError("Owned platform process stopped unexpectedly.")
            request = evidence / "request.json"
            if request.exists():
                command = json.loads(request.read_text(encoding="utf-8"))
                if command.get("run_id") != run_id:
                    raise RuntimeError("Lifecycle request does not belong to this environment.")
                request.unlink()
                if command["action"] == "stop":
                    break
                if command["action"] != "restart-api":
                    raise RuntimeError("Unknown lifecycle request.")
                state["status"] = "restarting"
                write_json(path, state)
                stop_host()
                process = start_host()
                state["api_pid"] = process.pid
                state["readiness"] = wait_http(f"{state['api_url']}/api/health/ready", process=process)
                state["status"] = "ready"
                write_json(path, state)
            time.sleep(0.25)
    except KeyboardInterrupt:
        outcome = "interrupted"
    except Exception as exc:
        outcome = "failed"
        state["failure_type"] = type(exc).__name__
        raise
    finally:
        cleanup_errors = []
        try:
            stop_host()
        except Exception:
            cleanup_errors.append("api")
        for kind, container_id in reversed(list(containers.items())):
            try:
                info = json.loads(docker("inspect", container_id))[0]
                if info["Config"]["Labels"].get(LABEL) != run_id:
                    raise RuntimeError("Container ownership changed; refusing cleanup.")
                with (evidence / f"{kind}.log").open("wb") as log:
                    subprocess.run(["docker", "logs", container_id], stdout=log, stderr=subprocess.STDOUT, timeout=15, check=False)
                docker("stop", "--time", "10", container_id)
                docker("rm", "-v", container_id)
            except Exception:
                cleanup_errors.append(kind)
        state["outcome"] = outcome
        state["status"] = "cleanup_failed" if cleanup_errors else outcome
        state["cleanup_status"] = "failed" if cleanup_errors else "complete"
        state["cleanup_errors"] = cleanup_errors
        state["finished_at"] = datetime.now(UTC).isoformat()
        write_json(path, state)
        if cleanup_errors:
            raise RuntimeError("Owned resources could not all be cleaned up; inspect environment.json.")


def request_action(action: str, evidence: Path) -> None:
    state = json.loads((evidence / "environment.json").read_text(encoding="utf-8"))
    if state["status"] != "ready":
        raise RuntimeError("Only a ready owned environment accepts lifecycle requests.")
    request = evidence / "request.json"
    if request.exists():
        raise RuntimeError("A lifecycle request is already pending.")
    temporary = evidence / "request-writing.json"
    with temporary.open("x", encoding="utf-8") as stream:
        json.dump({"action": action, "run_id": state["run_id"]}, stream)
    temporary.rename(request)
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        current = json.loads((evidence / "environment.json").read_text(encoding="utf-8"))
        if current["run_id"] != state["run_id"]:
            raise RuntimeError("Environment identity changed.")
        if action == "stop" and current["status"] == "stopped":
            return
        if action == "restart-api" and current["status"] == "ready" and current["api_generation"] > state["api_generation"]:
            return
        if current["status"] in {"cleanup_failed", "stopped", "failed", "interrupted"}:
            raise RuntimeError("Environment stopped before requested operation completed.")
        time.sleep(0.25)
    raise RuntimeError("Lifecycle request timed out; inspect owned environment logs.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop", "restart-api", "_host"))
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, default=WORKSPACE,
                        help="App workspace containing app/app.json; defaults to Community.")
    parser.add_argument("--identity-realm", type=Path,
                        help="Explicit synthetic common-ground realm fixture; defaults to Community's test realm.")
    parser.add_argument("--mongo-port", type=int, default=27443)
    parser.add_argument("--oidc-port", type=int, default=28443)
    parser.add_argument("--api-port", type=int, default=18443)
    parser.add_argument("--web-port", type=int, default=14443)
    parser.add_argument("--native-callback", choices=(NATIVE_CALLBACK,))
    parser.add_argument("--client-origin", choices=(NATIVE_ORIGIN,))
    args = parser.parse_args()
    evidence = args.evidence_dir.resolve()
    if not evidence.is_relative_to(EVIDENCE_ROOT.resolve()) or evidence == EVIDENCE_ROOT.resolve():
        parser.error("Use a new run directory under this worktree's .local/evidence/community-env/.")
    args.evidence_dir = evidence
    if any(not 1 <= port <= 65535 for port in (args.mongo_port, args.oidc_port, args.api_port, args.web_port)):
        parser.error("Service ports must be between 1 and 65535.")
    if len({args.mongo_port, args.oidc_port, args.api_port, args.web_port}) != 4:
        parser.error("Each service needs a distinct loopback port.")
    if bool(args.native_callback) != bool(args.client_origin):
        parser.error("Native acceptance requires both --native-callback and --client-origin.")
    try:
        if args.action == "_host":
            asyncio.run(host(args))
        elif args.action == "start":
            run(args, evidence)
        else:
            request_action(args.action, evidence)
    except Exception as exc:
        print(f"Local acceptance environment failed ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
