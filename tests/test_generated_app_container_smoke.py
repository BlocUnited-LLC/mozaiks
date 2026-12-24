from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.deployment_contract import (
    generate_deployment_artifacts,
)
from factory_app.workflows.AppGenerator.tools.requirements_scanner import scan_requirements
from mozaiksai.source_revision import is_runtime_requirement_line, runtime_requirement
from scripts import _docker_test_run as guard
from scripts._docker_test_run import DockerTestRun, docker_test_run
from tests.test_continuous_deterministic_materialization import _write_bundle
from tests.test_materialized_bundle_production_runtime import _assemble_from_payload


class _QuietFileHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _request_json(
    url: str,
    *,
    payload: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"} if body is not None else {},
        method="POST" if body is not None else "GET",
    )
    with urllib.request.urlopen(request, timeout=3) as response:
        return response.status, json.load(response)


@pytest.mark.asyncio
async def test_container_fixture_materializes_before_docker() -> None:
    files, _ = await _assemble_from_payload()
    page = yaml.safe_load(files["ui/pages/reports.yaml"])
    config = page["sections"][0]["config"]
    assert config["pagination_mode"] == "client"
    assert config["api_endpoint"] == "/api/modules/reports/list_reports"


def test_repo_host_image_serves_health() -> None:
    if os.environ.get("MOZAIKS_RUN_REPO_HOST_DOCKER_SMOKE") != "1":
        pytest.skip("set MOZAIKS_RUN_REPO_HOST_DOCKER_SMOKE=1 for the repository host smoke")

    root = Path(__file__).resolve().parents[1]
    with docker_test_run(workspace=root, peak_gib=8) as resources:
        resources.build(root, repo_host=True)
        resources.start([
            "--env", "AUTH_ENABLED=false",
            "--env", "AUTH_ANON_ACCESS=open",
            "--env", "RATE_LIMIT_ENABLED=false",
            "--env", "OPENAI_API_KEY=sk-test-placeholder",
            "--env", "MONGO_URI=mongodb://localhost:27017/ci_mozaiks",
        ])
        for _ in range(20):
            try:
                status, _health = _request_json("http://127.0.0.1:8000/api/health")
                if status == 200:
                    return
            except (OSError, json.JSONDecodeError):
                pass
            time.sleep(3)
        logs = resources.container_output("logs")
        pytest.fail(f"repo host image did not become healthy:\n{logs}")


@pytest.mark.asyncio
async def test_materialized_generated_app_image_boots_and_serves_runtime(
    tmp_path: Path,
) -> None:
    if os.environ.get("MOZAIKS_RUN_GENERATED_APP_DOCKER_SMOKE") != "1":
        pytest.skip("set MOZAIKS_RUN_GENERATED_APP_DOCKER_SMOKE=1 for the Docker smoke")

    with docker_test_run(workspace=tmp_path, peak_gib=6) as resources:
        await _exercise_generated_app(tmp_path, resources)


async def _exercise_generated_app(tmp_path: Path, resources: DockerTestRun) -> None:
    files, _ = await _assemble_from_payload()
    # A pushed commit makes the image install the real archive pin generated
    # apps ship; otherwise a wheel of this checkout is served locally instead.
    runtime_pin = os.environ.get("MOZAIKS_GENERATED_APP_RUNTIME_PIN", "").strip()
    repo_root = Path(__file__).parents[1]
    wheel_dir = tmp_path / "wheel"
    wheel_dir.mkdir()
    if not runtime_pin:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--no-build-isolation",
                "--wheel-dir",
                str(wheel_dir),
                str(repo_root),
            ],
            check=True,
            cwd=repo_root,
        )
    wheels = list(wheel_dir.glob("mozaiks-*.whl"))
    assert len(wheels) == (0 if runtime_pin else 1)
    resources.record_runtime(runtime_pin, wheels)

    package_port = _free_port()
    handler = partial(_QuietFileHandler, directory=str(wheel_dir))
    package_server = ThreadingHTTPServer(("0.0.0.0", package_port), handler)
    package_thread = threading.Thread(target=package_server.serve_forever, daemon=True)
    token = resources.run_id[:12]
    host_port = _free_port()
    app_root = tmp_path / "generated-app"
    mongo_uri = os.environ.get(
        "MOZAIKS_GENERATED_APP_SMOKE_MONGO_URI",
        "mongodb://host.docker.internal:27017/ci_generated_app",
    )
    try:
        package_thread.start()
        requirements = scan_requirements(
            files, runtime_requirement=runtime_requirement(runtime_pin or "0" * 40),
        ).splitlines()
        if not runtime_pin:
            runtime_line, = (index for index, line in enumerate(requirements) if is_runtime_requirement_line(line))
            requirements[runtime_line] = f"http://host.docker.internal:{package_port}/{wheels[0].name}"
        files["requirements.txt"] = "\n".join(requirements) + "\n"
        deployment = generate_deployment_artifacts(
            app_id="deterministic-reports",
            deployment_profile="production_container",
            include_dockerfiles=True,
            include_workflow=False,
            include_compose=False,
        )
        assert deployment["deploy_target_spec_errors"] == []
        assert deployment["bundle_errors"] == []
        files.update(deployment["artifacts"])
        _write_bundle(app_root, files)

        resources.build(app_root, mirror_python=True)
        resources.start([
            "--add-host", "host.docker.internal:host-gateway",
            "--publish",
            f"127.0.0.1:{host_port}:8000",
            "--env",
            "AUTH_ENABLED=false",
            "--env",
            "RATE_LIMIT_ENABLED=false",
            "--env",
            "OPENAI_API_KEY=sk-test-placeholder",
            "--env",
            "PYTHON_DOTENV_DISABLED=1",
            "--env",
            f"MONGO_URI={mongo_uri}",
            "--env",
            f"MOZAIKS_APP_DATABASE_NAME=ci_generated_app_{token}",
            "--env",
            f"MOZAIKS_APP_DATA_DATABASE_NAME=ci_generated_app_{token}",
        ])

        deadline = time.monotonic() + 90
        health: tuple[int, Any] | None = None
        while time.monotonic() < deadline:
            try:
                health = _request_json(f"http://127.0.0.1:{host_port}/api/health")
                if health[0] == 200 and health[1].get("status") == "healthy":
                    break
            except (OSError, urllib.error.URLError, json.JSONDecodeError):
                pass
            time.sleep(2)
        else:
            logs = resources.container_output("logs")
            pytest.fail(f"generated app image did not become healthy:\n{logs}")

        assert health is not None
        assert health[0] == 200
        assert health[1]["status"] == "healthy"
        # The host process itself runs as the unprivileged user, not as root.
        host_process_uid = resources.container_output("exec", "stat", "-c", "%u", "/proc/1")
        assert host_process_uid == "10001"
        page_status, page = _request_json(f"http://127.0.0.1:{host_port}/api/pages/reports")
        assert page_status == 200
        assert page["sections"][0]["config"]["api_endpoint"] == (
            "/api/modules/reports/list_reports"
        )

        action_status, action = _request_json(
            f"http://127.0.0.1:{host_port}/api/modules/reports/list_reports",
            payload={"params": {}},
        )
        assert action_status == 200
        assert action == {"reports": [{"id": "report-1", "title": "Readiness", "status": "ready"}]}
    finally:
        if package_thread.is_alive():
            package_server.shutdown()
            package_thread.join(timeout=5)
        package_server.server_close()


def _inventory(docker: guard._Docker) -> tuple[set[str], set[str], str]:
    # The independent Mongo service is never owned by the smoke controller.
    sentinel = docker.command(
        "container", "inspect", "--format", "{{.Id}} {{.State.StartedAt}} {{.State.Running}}",
        "mozaiks-ci-mongodb",
    )
    mongo_id, started, running = sentinel.split()
    guard._check_id("container", mongo_id)
    assert started and running == "true"
    containers = set(docker.command("container", "ls", "--all", "--quiet", "--no-trunc").splitlines())
    images = set(docker.command("image", "ls", "--all", "--quiet", "--no-trunc").splitlines())
    assert mongo_id in containers
    return containers, images, sentinel


def _hold_smoke(workspace: Path, ready: Connection) -> None:
    # No subprocess producers. Signal only after both IDs are durably recorded.
    with docker_test_run(workspace=workspace, peak_gib=6) as run:
        context = workspace / "pause"
        context.mkdir()
        (context / "Dockerfile").write_text(
            'FROM python:3.13-slim\nCMD ["python", "-c", "import time; time.sleep(300)"]\n'
        )
        image = run.build(context)
        container = run.start([])
        assert run._docker.command("container", "inspect", "--format", "{{.State.Running}}", container) == "true"
        ready.send((run.run_id, image, container))
        time.sleep(180)
        raise TimeoutError("Smoke controller did not receive the expected signal")


def _interrupt_smoke(workspace: Path, sig: signal.Signals) -> tuple[int, str, str, str]:
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    child = ctx.Process(target=_hold_smoke, args=(workspace, writer))
    with reader, writer:
        child.start()
        writer.close()
        try:
            if not reader.poll(180):
                pytest.fail("Timed out waiting for the guarded container")
            run_id, image, container = reader.recv()
            with pytest.raises(guard.GuardError, match="holds the host lease"), docker_test_run(
                workspace=workspace, peak_gib=6,
            ):
                pytest.fail("A second controller was admitted while the first was active")
            if sig == signal.SIGTERM:
                child.terminate()
            else:
                child.kill()
            child.join(90)
            assert child.exitcode == (128 + sig if sig == signal.SIGTERM else -sig)
            return child.pid, run_id, image, container
        finally:
            if child.is_alive():
                child.terminate()
                child.join(30)
            if child.is_alive():
                child.kill()
                child.join(10)
            child.close()


@pytest.mark.parametrize("mode", ["term", "kill"])
def test_ci_docker_interruption(tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str) -> None:
    if os.environ.get("MOZAIKS_RUN_DOCKER_RECOVERY_SMOKE") != "1":
        pytest.skip("set MOZAIKS_RUN_DOCKER_RECOVERY_SMOKE=1 on an isolated Linux infra runner")

    with docker_test_run(workspace=tmp_path, peak_gib=6) as baseline:
        before_containers, before_images, sentinel = _inventory(baseline._docker)
        daemon, source = baseline._receipt.daemon, baseline._receipt.revision

    sig = signal.SIGTERM if mode == "term" else signal.SIGKILL
    pid, run_id, image, container = _interrupt_smoke(tmp_path, sig)
    assert container not in before_containers and image not in before_images
    orphan = sig == signal.SIGKILL
    with guard._exclusive() as db:
        state, raw = db.execute("SELECT state, evidence FROM runs WHERE id=?", (run_id,)).fetchone()
        record = guard._Receipt(**json.loads(raw))
        assert (record.run, record.pid, record.daemon, record.revision) == (run_id, pid, daemon, source)
        assert (record.image, record.container) == (image, container)
        assert record.processes_stopped is True and not record.allocating
        assert (state, record.outcome) == (("pending", "running") if orphan else ("closed", "cancelled"))
        # Inspect without admitting a new run. Only restart may reap a hard-killed owner.
        config = tmp_path / "inspect"
        config.mkdir(mode=0o700)
        docker = guard._Docker(str(config))
        for kind in ("container", "image"):
            assert (docker.owned(record, kind) is not None) == orphan

    with docker_test_run(workspace=tmp_path, peak_gib=6) as restarted:
        assert (restarted._receipt.daemon, restarted._receipt.revision) == (daemon, source)
        state, raw = restarted._db.execute("SELECT state, evidence FROM runs WHERE id=?", (run_id,)).fetchone()
        expected = "interrupted" if orphan else "cancelled"
        record.outcome = expected
        assert state == "closed" and guard._Receipt(**json.loads(raw)) == record
        containers, images, current = _inventory(restarted._docker)
        assert current == sentinel and before_containers <= containers and before_images <= images
        assert container not in containers and image not in images

    # Retain one allowlisted receipt in the job log, never upload the ledger or inventory.
    digest = hashlib.sha256(f"{run_id} {image} {container}".encode()).hexdigest()
    with capsys.disabled():
        print(f"Docker interruption source={source} ids_sha256={digest} outcome={expected} "
              "lease=exclusive owned=removed unrelated=preserved", flush=True)
