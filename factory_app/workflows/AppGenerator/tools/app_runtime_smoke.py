"""Runtime smoke gates: boot an app bundle and use it as two people.

Production generated-app acceptance uses a contained Docker app with private
MongoDB and a separate source-free observer. The direct host child path remains
for trusted repository fixtures. Both paths load through the platform's
``AppLoader``, apply declared indexes and migrations, and exercise module
actions as synthetic signed-in principals.

Every check is derived from the bundle's own contracts: ``data/contract.json``
collections, their canonical CRUD and versioned actions, ``module.yaml`` schemas, gates and
surfaces, ``config/subscriptions.yaml`` plans and assignment store, and the
token scopes and role permissions ``config/auth.yaml`` grants. Optional module
``contracts/fixtures.yaml`` files supply bounded inputs and prerequisite calls;
the observer, never a fixture, owns required coverage and pass/fail criteria.

The trusted-fixture child path starts this module with a restricted environment,
uses a disposable host database and enforces a hard time limit. Production
acceptance never invokes that path. Both paths dispatch in enforce mode with an
empty platform hook registry, in-memory audit and no usage metering. Startup
services are not started because they run outside module dispatch with their
own clients.

The direct trusted-fixture smoke records an event rejected by the runtime as
its own failed check. The contained external observer cannot see that internal
rejection. Generated-app acceptance records this limit in its versioned scope
without claiming the candidate made no invalid emission attempt.
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from anyio import CancelScope
from fastapi import FastAPI, Request
from httpx import HTTPError, TimeoutException

from mozaiksai.core.adapters.local_docker_cli import _docker_cli_env, _docker_prefix

logger = logging.getLogger(__name__)

SMOKE_CONTRACT_VERSION = "1.0"
GENERATED_ACCEPTANCE_SCOPE_VERSION = "2.0"
SMOKE_TIMEOUT_SECONDS = 60.0
_CHILD_MODULE = "factory_app.workflows.AppGenerator.tools.app_runtime_smoke"
_EVENT_PREFIX = "@@mozaiks-runtime-smoke@@ "
_SMOKE_DATABASE_PREFIX = "mozaiks_runtime_smoke_"
_CONTAINED_APP_ROOT = PurePosixPath("/workspace/app")
_CONTAINED_PLAN_ROOT = PurePosixPath("/workspace/plan")
_STOCK_USER_POSTS_PROOF = ".verified-stock-user-posts"
_CONTAINED_IMAGE = "mozaiks-sandbox:local"
_GENERATED_LOAD_TIMEOUT_SECONDS = 90
_GENERATED_LOAD_RESULT_LIMIT = 128 * 1024
_MAX_IMPORTED_SOURCE_BYTES = 64_000_000
_MAX_IMPORTED_SOURCE_FILES = 4096
_CONTAINER_STARTUP_SECONDS = 20.0
_CONTAINER_STDOUT_LIMIT_BYTES = 4_000_000
_CONTAINER_STDERR_LIMIT_BYTES = 256_000
_PING_TIMEOUT_SECONDS = 5.0
_STEP_TIMEOUT_SECONDS = 20.0
_REQUEST_TIMEOUT_SECONDS = 10.0
_UNREACHABLE_SURFACES = frozenset({"internal", "admin_internal"})
_RUNTIME_LOGGER = "mozaiks.workflow"
# Contained mode: the probe tags each call, and the app container keeps the
# action exception its runtime logged for that call, so a failed check can
# name the error as it does in-process. The app is untrusted: its answer is
# bounded, and a path is kept only when it names a bundle file.
_SMOKE_CALL_HEADER = "x-mozaiks-smoke-call"
_SMOKE_CALL_ID = re.compile(r"[0-9a-f]{32}")
_SMOKE_CALL: contextvars.ContextVar[str | None] = contextvars.ContextVar("mozaiks_smoke_call", default=None)
_SERVED_EXCEPTION_CALLS = 256
_SERVED_EXCEPTION_LIMIT = 500
_BUNDLE_FILE_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,255}")
# The child's environment: what a Python process needs to start on this OS. No
# other host variable (secrets, provider keys, MONGO_URI, MOZAIKS_*) is passed.
_CHILD_ENVIRONMENT = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
                      "APPDATA",  # Windows Python needs this to locate its installed user-site packages.
                      "LANG", "LC_ALL", "LC_CTYPE")

_FIX_SUGGESTION = (
    "Fix the named generated file so the app boots and its declared module actions behave as the "
    "data contract, module.yaml and config/subscriptions.yaml declare when two signed-in users use it."
)


# --------------------------------------------------------------------------- parent: database and child process


def resolve_smoke_mongo_uri() -> str | None:
    """The host's configured Mongo URI, or None when no database is configured."""
    from mozaiksai.core.secrets import inspect_secret_config, resolve_secret

    try:
        if not inspect_secret_config("MONGO_URI").configured:
            return None
        return str(resolve_secret("MONGO_URI") or "").strip() or None
    except Exception as exc:  # secret policy failure; never log the value
        logger.warning("APP_RUNTIME_SMOKE_DATABASE_UNAVAILABLE: %s", type(exc).__name__)
        return None


def child_environment() -> dict[str, str]:
    """The child's whole environment: OS essentials plus the import roots of this very code."""
    environment = {name: os.environ[name] for name in _CHILD_ENVIRONMENT if os.environ.get(name)}
    roots: list[str] = []
    for package_name in ("mozaiksai", "factory_app", "logs"):
        package = sys.modules.get(package_name) or __import__(package_name)
        root = str(Path(str(package.__file__)).resolve().parents[1])
        if root not in roots:
            roots.append(root)
    environment.update({
        "PYTHONPATH": os.pathsep.join(roots),
        "PYTHON_DOTENV_DISABLED": "1",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return environment


@dataclass
class _ChildRun:
    stdout: str
    stderr: str
    returncode: int | None
    timed_out: bool
    cleanup_failed: bool = False
    output_truncated: bool = False
    contained: bool = False
    app_exited: bool = False


class _ChildProcess:
    """One child run; ``kill`` is safe to call from another thread."""

    def __init__(self) -> None:
        self.process: subprocess.Popen[str] | None = None
        self.cancelled = False

    def run(self, app_root: Path, request: dict[str, Any], timeout_seconds: float) -> _ChildRun:
        environment = child_environment()
        environment["USERPROFILE" if os.name == "nt" else "HOME"] = str(app_root.parent)
        self.process = subprocess.Popen(
            [sys.executable, "-m", _CHILD_MODULE],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            env=environment, cwd=str(app_root.parent),
        )
        if self.cancelled:  # the gate was cancelled while the process was being created
            self.process.kill()
        try:
            stdout, stderr = self.process.communicate(input=json.dumps(request), timeout=timeout_seconds)
            return _ChildRun(stdout, stderr, self.process.returncode, False)
        except subprocess.TimeoutExpired:
            self.process.kill()
            stdout, stderr = self.process.communicate()
            return _ChildRun(stdout, stderr, None, True)

    def kill(self) -> None:
        self.cancelled = True
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait()


async def run_app_runtime_smoke(
    app_root: Path, *, mongo_uri: str | None, timeout_seconds: float = SMOKE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Boot the bundle at ``app_root`` in a child process on a disposable database and use it as two users."""
    started = time.monotonic()
    if not mongo_uri:
        return _skipped("no database configured", started=started)
    if not (app_root / "app.json").is_file():
        return _skipped("the bundle has no app.json to boot", started=started)
    from motor.motor_asyncio import AsyncIOMotorClient

    client: Any = AsyncIOMotorClient(mongo_uri, serverSelectionTimeoutMS=int(_PING_TIMEOUT_SECONDS * 1000))
    try:
        try:
            await asyncio.wait_for(client.admin.command("ping"), timeout=_PING_TIMEOUT_SECONDS)
        except Exception as exc:
            reason = _redact(f"database unreachable ({type(exc).__name__}: {exc})", mongo_uri)
            return _skipped(reason, started=started)
        database_name = f"{_SMOKE_DATABASE_PREFIX}{uuid4().hex[:20]}"
        request = {"app_root": str(app_root), "mongo_uri": mongo_uri, "database_name": database_name}
        child = _ChildProcess()
        try:
            run = await asyncio.to_thread(child.run, app_root, request, timeout_seconds)
        except BaseException:
            # ASGI cancellation must not leave generated code running.
            with CancelScope(shield=True):
                await asyncio.to_thread(child.kill)
            raise
        finally:
            with CancelScope(shield=True):
                try:
                    await client.drop_database(database_name)
                except Exception as exc:
                    logger.warning("APP_RUNTIME_SMOKE_DROP_FAILED: database=%s error=%s", database_name, type(exc).__name__)
        return _child_result(run, mongo_uri=mongo_uri, timeout_seconds=timeout_seconds, started=started)
    finally:
        client.close()


def _is_link_or_reparse(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _copy_imported_app(
    app_root: Path, destination: Path, *, expected_sha256: Mapping[str, str] | None = None,
) -> None:
    """Copy only regular staged app files into the sole host path mounted by Docker."""
    root_stat = app_root.lstat()
    if _is_link_or_reparse(root_stat) or not stat.S_ISDIR(root_stat.st_mode):
        raise ValueError("imported app root must be a directory, not a symlink")
    # Only this inner tree is mounted, under a fixed non-host UID.
    destination.mkdir()
    destination.chmod(0o755)
    total_bytes = 0
    file_count = 0
    copied_paths: set[str] = set()
    def fail_walk(error: OSError) -> None:
        raise error

    for root, directories, files in os.walk(app_root, followlinks=False, onerror=fail_walk):
        source_dir = Path(root)
        relative_dir = source_dir.relative_to(app_root)
        for name in directories:
            source = source_dir / name
            source_stat = source.lstat()
            if _is_link_or_reparse(source_stat) or not stat.S_ISDIR(source_stat.st_mode):
                raise ValueError("imported app contains a directory link")
            target_directory = destination / relative_dir / name
            target_directory.mkdir()
            target_directory.chmod(0o755)
        for name in files:
            source = source_dir / name
            relative_path = (relative_dir / name).as_posix()
            if expected_sha256 is not None and relative_path not in expected_sha256:
                raise ValueError("imported app contains a file outside the verified source")
            source_stat = source.lstat()
            if (_is_link_or_reparse(source_stat) or not stat.S_ISREG(source_stat.st_mode)
                    or source_stat.st_nlink != 1):
                raise ValueError("imported app contains a link or special file")
            file_count += 1
            total_bytes += source_stat.st_size
            if file_count > _MAX_IMPORTED_SOURCE_FILES or total_bytes > _MAX_IMPORTED_SOURCE_BYTES:
                raise ValueError("imported app exceeds the source smoke limit")
            target = destination / relative_dir / name
            digest = hashlib.sha256()
            with source.open("rb") as reader, target.open("xb") as writer:
                copied = 0
                while chunk := reader.read(1024 * 1024):
                    copied += len(chunk)
                    if copied > source_stat.st_size:
                        raise ValueError("imported app changed while staging")
                    digest.update(chunk)
                    writer.write(chunk)
                if copied != source_stat.st_size:
                    raise ValueError("imported app changed while staging")
            if expected_sha256 is not None and digest.hexdigest() != expected_sha256[relative_path]:
                raise ValueError("imported app bytes differ from the verified source")
            target.chmod(0o644)
            copied_paths.add(relative_path)
    if expected_sha256 is not None and copied_paths != set(expected_sha256):
        raise ValueError("imported app is missing a verified source file")
    if not (destination / "app.json").is_file():
        raise ValueError("imported app has no app.json")


def _probe_plan_paths(staged_root: Path) -> list[Path]:
    """The declarative input allowlist shared by staging and fixture validation."""
    paths = [Path("app.json"), Path("data/contract.json"), Path("config/auth.yaml"),
             Path("config/subscriptions.yaml")]
    modules_root = staged_root / "modules"
    if modules_root.is_dir():
        paths.extend(Path("modules") / module.name / relative
                     for module in sorted(modules_root.iterdir()) if module.is_dir()
                     for relative in ("module.yaml", "contracts/fixtures.yaml"))
    return paths


def _has_stock_user_posts(app_root: Path) -> bool:
    """Recognize only the complete shipped implementation; smoke fixtures supply inputs."""
    from mozaiksai.resources import resolve_factory_app_root

    installed = app_root / "modules/user_posts"
    factory = resolve_factory_app_root()
    if not installed.is_dir() or factory is None:
        return False
    template = factory / "build_context/social/templates/modules/user_posts"
    expected = {p.relative_to(template) for p in template.rglob("*")
                if p.is_file() and "__pycache__" not in p.relative_to(template).parts}
    actual = {p.relative_to(installed) for p in installed.rglob("*") if p.is_file()}
    actual.discard(Path("contracts/fixtures.yaml"))
    return bool(expected) and actual == expected and all(
        (template / path).read_bytes() == (installed / path).read_bytes() for path in expected
    )


def _copy_probe_plan(staged_root: Path, plan_root: Path) -> None:
    """Give the observer declarative contracts only; app Python stays in the other container."""
    plan_root.mkdir()
    plan_root.chmod(0o755)
    for relative in _probe_plan_paths(staged_root):
        source = staged_root / relative
        if source.is_file():
            target = plan_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            target.chmod(0o644)
            for directory in target.parents:
                if directory == plan_root:
                    break
                directory.chmod(0o755)
    if _has_stock_user_posts(staged_root):
        # The host builds this read-only plan; the app container never mounts it.
        proof = plan_root / _STOCK_USER_POSTS_PROOF
        proof.touch()
        proof.chmod(0o644)


def _container_removed(name: str, *, config_dir: str) -> bool:
    """Force removal and verify that Docker no longer knows the container."""
    command = _docker_prefix(config_dir)
    environment = _docker_cli_env()
    try:
        subprocess.run([*command, "rm", "-f", name], capture_output=True, timeout=10,
                       check=False, env=environment)
        remaining = subprocess.run(
            [*command, "ps", "-a", "--filter", f"name=^/{name}$", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=5, check=False, env=environment,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return remaining.returncode == 0 and name not in remaining.stdout.splitlines()


class _ContainedDockerProcess:
    """Run untrusted app and image-owned observer in separate container processes."""

    def __init__(self) -> None:
        self.name = f"mozaiks-imported-smoke-{uuid4().hex[:20]}"
        self.probe_name = f"{self.name}-observer"
        self._config = tempfile.TemporaryDirectory(prefix="mozaiks-smoke-docker-cli-")
        self._docker_command = _docker_prefix(self._config.name)
        self._docker_environment = _docker_cli_env()
        self.app_process: subprocess.Popen[bytes] | None = None
        self.probe_process: subprocess.Popen[bytes] | None = None
        self.cancelled = False
        self.run_started = threading.Event()
        self.registration_done = threading.Event()

    def close(self) -> None:
        self._config.cleanup()

    def run(self, app_root: Path, plan_root: Path, image: str, timeout_seconds: float,
            observer_nonce: str) -> _ChildRun:
        database_name = f"{_SMOKE_DATABASE_PREFIX}{observer_nonce[:20]}"
        app_command = [
            *self._docker_command, "create", "--log-driver=none", "--name", self.name,
            "--network=none", "--read-only", "--init", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--pids-limit=128",
            "--memory=1g", "--memory-swap=1g", "--cpus=1",
            "--user=10001:10001",
            "--tmpfs=/tmp:rw,nosuid,nodev,size=512m",
            "--tmpfs=/workspace/logs:rw,nosuid,nodev,size=16m",
            f"--mount=type=bind,source={app_root},target={_CONTAINED_APP_ROOT},readonly",
            "--env=PYTHON_DOTENV_DISABLED=1", "--env=PYTHONDONTWRITEBYTECODE=1",
            "--env=PYTHONUNBUFFERED=1", "--env=MONGO_URI=",
            image, "python", "-m", _CHILD_MODULE, "--contained-serve", database_name, observer_nonce,
        ]
        probe_command = [
            *self._docker_command, "create", "--log-driver=none", "--name", self.probe_name,
            f"--network=container:{self.name}", "--read-only", "--init", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--pids-limit=128",
            "--memory=1g", "--memory-swap=1g", "--cpus=1",
            "--user=10001:10001",
            "--tmpfs=/tmp:rw,nosuid,nodev,size=64m",
            "--tmpfs=/workspace/logs:rw,nosuid,nodev,size=16m",
            f"--mount=type=bind,source={plan_root},target={_CONTAINED_PLAN_ROOT},readonly",
            "--env=PYTHON_DOTENV_DISABLED=1", "--env=PYTHONDONTWRITEBYTECODE=1",
            "--env=PYTHONUNBUFFERED=1", "--env=MONGO_URI=",
            image, "python", "-m", _CHILD_MODULE, "--trusted-probe", database_name, observer_nonce,
        ]
        timed_out = False
        output = [bytearray() for _ in range(4)]
        truncated = [False] * 4
        returncode: int | None = None
        creation_error = ""
        readers: list[threading.Thread] = []

        def drain(process: subprocess.Popen[bytes], index: int, limit: int) -> None:
            stream = process.stdout if index % 2 == 0 else process.stderr
            assert stream is not None
            try:
                while chunk := os.read(stream.fileno(), 8192):
                    remaining = max(0, limit - len(output[index]))
                    output[index].extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        truncated[index] = True
            except OSError:
                truncated[index] = True

        def attach(process: subprocess.Popen[bytes], stdout_index: int) -> None:
            for index, limit in ((stdout_index, _CONTAINER_STDOUT_LIMIT_BYTES),
                                 (stdout_index + 1, _CONTAINER_STDERR_LIMIT_BYTES)):
                reader = threading.Thread(target=drain, args=(process, index, limit), daemon=True)
                reader.start()
                readers.append(reader)

        def register(command: list[str]) -> bool:
            nonlocal creation_error
            try:
                created = subprocess.run(
                    command, stdin=subprocess.DEVNULL, capture_output=True,
                    timeout=_CONTAINER_STARTUP_SECONDS, check=False,
                    env=self._docker_environment,
                )
                if created.returncode == 0:
                    return True
                creation_error = "Docker could not register the contained smoke"
            except (OSError, subprocess.TimeoutExpired):
                creation_error = "Docker container registration did not complete"
            return False

        self.run_started.set()
        if self.cancelled:
            self.registration_done.set()
            return _ChildRun("", "contained smoke was cancelled before registration", None, False, contained=True)
        try:
            if register(app_command) and not self.cancelled:
                self.app_process = subprocess.Popen(
                    [*self._docker_command, "start", "--attach", self.name],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=self._docker_environment,
                )
                attach(self.app_process, 0)
                # Docker needs the app container running before a second container
                # can join its isolated loopback namespace.
                deadline = time.monotonic() + _CONTAINER_STARTUP_SECONDS
                while time.monotonic() < deadline and not self.cancelled:
                    inspected = subprocess.run(
                        [*self._docker_command, "inspect", "--format", "{{.State.Running}}", self.name],
                        capture_output=True, text=True, timeout=5, check=False,
                        env=self._docker_environment,
                    )
                    if inspected.returncode == 0 and inspected.stdout.strip() == "true":
                        break
                    if self.app_process.poll() is not None:
                        break
                    time.sleep(0.1)
                else:
                    creation_error = "Contained app did not start"
                if not creation_error and not self.cancelled and register(probe_command):
                    self.probe_process = subprocess.Popen(
                        [*self._docker_command, "start", "--attach", self.probe_name],
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        env=self._docker_environment,
                    )
                    attach(self.probe_process, 2)
            self.registration_done.set()
            if self.probe_process is not None:
                try:
                    self.probe_process.wait(timeout=timeout_seconds)
                    returncode = self.probe_process.returncode
                except subprocess.TimeoutExpired:
                    timed_out = True
                    self.probe_process.kill()
                    self.probe_process.wait(timeout=5)
        finally:
            self.registration_done.set()
            app_exited = self.app_process is not None and self.app_process.poll() is not None
            cleanup_failed = not _container_removed(self.probe_name, config_dir=self._config.name)
            cleanup_failed = not _container_removed(self.name, config_dir=self._config.name) or cleanup_failed
            for reader in readers:
                reader.join(timeout=5)
            if any(reader.is_alive() for reader in readers):
                truncated[2] = True
        return _ChildRun(
            output[2].decode("utf-8", errors="replace"),
            creation_error or output[3].decode("utf-8", errors="replace")
            or output[1].decode("utf-8", errors="replace"),
            returncode, timed_out, cleanup_failed=cleanup_failed,
            output_truncated=any(truncated), contained=True, app_exited=app_exited,
        )

    def kill(self) -> None:
        self.cancelled = True
        if not self.run_started.is_set():
            return
        if not self.registration_done.wait(timeout=2 * _CONTAINER_STARTUP_SECONDS + 5):
            raise RuntimeError("Docker container registration could not be confirmed during cancellation")
        try:
            for process in (self.probe_process, self.app_process):
                if process is not None and process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
        finally:
            _container_removed(self.probe_name, config_dir=self._config.name)
            _container_removed(self.name, config_dir=self._config.name)


def preflight_contained_imported_smoke(
    *, image: str | None = None, expected_image_id: str | None = None,
) -> str:
    """Require Docker and the exact trusted image ID before imported-source staging."""
    from mozaiksai.core.adapters.docker_sandbox import docker_available

    if not docker_available():
        raise RuntimeError("contained Docker validation is unavailable")
    pinned_image_id = expected_image_id or os.environ.get("MOZAIKS_IMPORTED_SMOKE_IMAGE_ID")
    if not pinned_image_id:
        raise RuntimeError("contained validator image identity is unconfigured")
    selected_image = image or os.environ.get("DOCKER_SANDBOX_IMAGE") or _CONTAINED_IMAGE
    try:
        with tempfile.TemporaryDirectory(prefix="mozaiks-smoke-docker-cli-") as config_dir:
            inspected = subprocess.run(
                [*_docker_prefix(config_dir), "image", "inspect", "--format", "{{.Id}}", selected_image],
                capture_output=True, text=True, timeout=5, check=False, env=_docker_cli_env(),
            )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("contained Docker image is unavailable") from None
    image_id = inspected.stdout.strip() if inspected.returncode == 0 else ""
    if image_id != pinned_image_id or not image_id.startswith("sha256:") or len(image_id) != 71:
        raise RuntimeError("contained Docker image is unavailable")
    return image_id


async def run_contained_imported_app_runtime_smoke(
    app_root: Path, *, timeout_seconds: float = SMOKE_TIMEOUT_SECONDS, image: str | None = None,
    expected_source_sha256: Mapping[str, str] | None = None,
    expected_image_id: str | None = None,
) -> dict[str, Any]:
    """Smoke verified imported bytes with a private MongoDB and no container egress."""
    started = time.monotonic()
    if not expected_source_sha256:
        return _imported_observer_scope(_contained_unavailable(
            "verified imported-source digests are unavailable", started=started,
        ))
    try:
        image_id = await asyncio.to_thread(
            preflight_contained_imported_smoke, image=image, expected_image_id=expected_image_id,
        )
    except RuntimeError as exc:
        return _imported_observer_scope(_contained_unavailable(str(exc), started=started))
    with tempfile.TemporaryDirectory(prefix="mozaiks-imported-smoke-") as temporary:
        staged_root = Path(temporary) / "app"
        plan_root = Path(temporary) / "plan"
        try:
            _copy_imported_app(app_root, staged_root, expected_sha256=expected_source_sha256)
            _copy_probe_plan(staged_root, plan_root)
        except (OSError, ValueError) as exc:
            return _imported_observer_scope(_summary([{
                "check": "smoke.source", "status": "failed", "path": None,
                "message": f"Imported app cannot be staged safely: {type(exc).__name__}: {exc}",
            }], {}, started=started))
        child = _ContainedDockerProcess()
        observer_nonce = uuid4().hex
        try:
            run = await asyncio.to_thread(child.run, staged_root, plan_root, image_id, timeout_seconds,
                                          observer_nonce)
        except Exception as exc:
            with CancelScope(shield=True):
                await asyncio.to_thread(child.kill)
            return _imported_observer_scope(_summary([{
                "check": "smoke.container", "status": "failed", "path": None,
                "message": f"Contained runtime smoke could not complete: {type(exc).__name__}.",
            }], {}, started=started))
        except BaseException:
            with CancelScope(shield=True):
                await asyncio.to_thread(child.kill)
            raise
        finally:
            child.close()
        result = _child_result(run, mongo_uri="", timeout_seconds=timeout_seconds, started=started)
        events = _events(run.stdout)
        boot = [index for index, event in enumerate(events) if event.get("event") == "outcome"
                and event.get("check") == "boot.http_ready" and event.get("status") == "passed"]
        done = [index for index, event in enumerate(events) if event.get("event") == "done"]
        valid_receipt = (bool(events) and len(boot) == 1 and len(done) == 1
                         and boot[0] < done[0] == len(events) - 1
                         and all(event.get("observer_nonce") == observer_nonce for event in events))
        if result["status"] == "passed" and not valid_receipt:
            result = _summary([*result["results"], {
                "check": "smoke.observer", "status": "failed", "path": None,
                "message": "The external observer did not return one matching boot and completion receipt.",
            }], result, started=started)
        result["validator_image_id"] = image_id
        result["source_content_sha256"] = hashlib.sha256(json.dumps(
            expected_source_sha256, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        if result["status"] == "passed" and valid_receipt:
            result["observer_origin"] = "trusted_external_probe_v1"
            result["observer_run_id"] = observer_nonce
            result["observed_boot"] = {"check": "boot.http_ready", "status": "passed"}
            result["observer_completion_verified"] = True
            result["observer_cleanup_verified"] = not run.cleanup_failed
        return _imported_observer_scope(result)


def _preflight_generated_image() -> str:
    """Resolve a locally inspected image ID before generated bytes are staged."""
    from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
        APP_RUNTIME_IMAGE_ENV,
        configured_app_runtime_image_id,
    )

    image_id = configured_app_runtime_image_id()
    if image_id is None:
        raise RuntimeError(
            f"{APP_RUNTIME_IMAGE_ENV} does not name a local app test image ID (sha256:...); "
            "build infra/docker/Dockerfile.preview and set it, as scripts/run-studio.ps1 "
            "does in a Mozaiks source checkout"
        )

    # The local-only CLI owner is being integrated separately. Its absence must
    # keep this draft's generated acceptance path closed.
    from mozaiksai.core.adapters.docker_sandbox import docker_available

    if not docker_available():
        raise RuntimeError("contained Docker validation is unavailable")
    with tempfile.TemporaryDirectory(prefix="mozaiks-docker-cli-") as config_dir:
        try:
            inspected = subprocess.run(
                [*_docker_prefix(config_dir), "image", "inspect", "--format", "{{.Id}}", image_id],
                capture_output=True, text=True, timeout=5, check=False, env=_docker_cli_env(),
            )
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("contained Docker image is unavailable") from None
    if inspected.returncode != 0 or inspected.stdout.strip() != image_id:
        raise RuntimeError("contained Docker image is unavailable")
    return image_id


def _generated_source_digests(files: Mapping[str, str | bytes]) -> dict[str, str]:
    from mozaiksai.core.runtime.app.paths import APP_BINARY_ASSET_SUFFIXES

    if not files or len(files) > _MAX_IMPORTED_SOURCE_FILES:
        raise ValueError("generated app exceeds the contained source limit")
    digests: dict[str, str] = {}
    total = 0
    for raw_path, content in files.items():
        if not isinstance(raw_path, str) or not isinstance(content, (str, bytes)):
            raise ValueError("generated app contains invalid source content")
        path = PurePosixPath(raw_path.replace("\\", "/"))
        if (not raw_path or path.is_absolute() or ":" in raw_path or "\x00" in raw_path
                or any(part == ".." for part in path.parts) or str(path) == "."
                or str(path) in digests):
            raise ValueError("generated app contains an unsafe source path")
        if isinstance(content, bytes) and path.suffix.lower() not in APP_BINARY_ASSET_SUFFIXES:
            raise ValueError("generated app contains non-text source content")
        data = content.encode("utf-8") if isinstance(content, str) else content
        total += len(data)
        if total > _MAX_IMPORTED_SOURCE_BYTES:
            raise ValueError("generated app exceeds the contained source limit")
        digests[str(path)] = hashlib.sha256(data).hexdigest()
    if "app.json" not in digests:
        raise ValueError("generated app has no app.json")
    return digests


def _source_content_sha256(digests: Mapping[str, str]) -> str:
    return hashlib.sha256(json.dumps(
        digests, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def generated_acceptance_scope() -> dict[str, Any]:
    """The narrower claim made only by contained generated-app acceptance."""
    return {
        "version": GENERATED_ACCEPTANCE_SCOPE_VERSION,
        "excluded_observer_checks": ["event_rejection"],
    }


def generated_smoke_evidence_issue(
    result: Mapping[str, Any], files: Mapping[str, str | bytes], expected_image_id: str,
) -> str | None:
    """Check the host-owned observer evidence before applying the generated scope."""
    try:
        expected_source_digest = _source_content_sha256(_generated_source_digests(files))
    except (UnicodeError, ValueError):
        return "generated source identity could not be verified"
    if result.get("status") != "passed" or result.get("passed") is not True:
        return "the external observer did not pass"
    if result.get("observer_unverified_checks") != ["event_rejection"]:
        return "the external observer's unverified checks differ from the generated scope"
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", expected_image_id)
            or result.get("validator_image_id") != expected_image_id):
        return "the external observer image identity does not match the pinned image"
    if result.get("source_content_sha256") != expected_source_digest:
        return "the external observer source identity does not match the generated snapshot"
    if (result.get("observer_origin") != "trusted_external_probe_v1"
            or not re.fullmatch(r"[0-9a-f]{32}", str(result.get("observer_run_id") or ""))
            or result.get("observed_boot") != {"check": "boot.http_ready", "status": "passed"}
            or result.get("observer_completion_verified") is not True):
        return "the external observer boot and completion receipts were not verified"
    if result.get("observer_cleanup_verified") is not True:
        return "the external observer container cleanup was not verified"
    outcomes = result.get("results")
    checks = result.get("checks")
    if (not isinstance(outcomes, list) or not outcomes
            or not all(isinstance(row, dict) and isinstance(row.get("check"), str)
                       and row.get("status") in ("passed", "not_run") for row in outcomes)
            or sum(row.get("check") == "boot.http_ready" and row.get("status") == "passed"
                   for row in outcomes) != 1
            or not isinstance(checks, list) or len(checks) != 1
            or not isinstance(checks[0], dict) or checks[0].get("id") != "app_runtime_smoke"
            or checks[0].get("status") != "passed" or checks[0].get("passed") is not True
            or result.get("failed_tests") != []):
        return "the external observer runtime checks did not all complete successfully"
    details = checks[0].get("details")
    if (not isinstance(details, dict) or details.get("status") != "passed"
            or details.get("check_count") != sum(row["status"] == "passed" for row in outcomes)
            or details.get("failed_check_count") != 0
            or details.get("not_run_check_count") != sum(row["status"] == "not_run" for row in outcomes)):
        return "the external observer runtime check summary does not match its outcomes"
    # Older validator images can report green CRUD without ever calling a
    # custom action. Require positive evidence for the actual candidate.
    try:
        required = _required_mutation_checks(files)
    except (ValueError, KeyError, TypeError, AttributeError):
        return "the generated mutation inventory could not be verified"
    missing = required - {row["check"] for row in outcomes if row["status"] == "passed"}
    if missing:
        return "the validator image did not verify " + ", ".join(sorted(missing))
    return None


def _required_mutation_checks(files: Mapping[str, str | bytes]) -> set[str]:
    from mozaiksai.core.runtime.persistence.collection_writes import (
        EXPECTED_UPDATED_AT,
        versioned_record_target,
    )
    from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections
    from mozaiksai.core.workflow.generator_support.module_action_inventory import (
        module_action_index,
    )

    # Resolve the same file names as the validated source digest, including Windows paths.
    sources = {str(PurePosixPath(p.replace("\\", "/"))): s for p, s in files.items() if isinstance(s, str)}
    if "data/contract.json" not in sources:
        return set()
    manifests = {p: s for p, s in sources.items() if p.endswith("/module.yaml")}
    index = module_action_index(manifests)
    collections: dict[str, list[dict[str, Any]]] = {}
    for owner, kind, row in iter_data_contract_collections(json.loads(sources["data/contract.json"])):
        if kind == "module":
            collections.setdefault(owner, []).append(row)
    return {
        f"mutation.{module}.{name}"
        for module, actions in index.items() for name, action in actions.items()
        if isinstance(schema := action.get("input_schema"), dict)
        and EXPECTED_UPDATED_AT in (required := schema.get("required") or ())
        and versioned_record_target(collections.get(module, []), required) is not None
    }


def _generated_scope_pending(result: dict[str, Any], reason: str) -> dict[str, Any]:
    """Retain observer evidence while refusing an incomplete generated claim."""
    result.pop("acceptance_scope", None)
    result["status"] = "pending"
    result["passed"] = None
    result["skipped_reason"] = reason
    result["checks"] = [{
        "id": "app_runtime_smoke", "status": "pending", "passed": None,
        "message": f"Contained runtime acceptance awaits {reason}.",
        "details": {"status": "pending", "blocking": True},
    }]
    return result


def apply_generated_acceptance_scope(
    result: dict[str, Any], files: Mapping[str, str | bytes], expected_image_id: str,
) -> dict[str, Any]:
    """Admit only the exact generated scope on a fully verified observer run."""
    if result.get("status") != "passed":
        result.pop("acceptance_scope", None)
        return result
    issue = generated_smoke_evidence_issue(result, files, expected_image_id)
    if not issue and ("acceptance_scope" in result
                      and result["acceptance_scope"] != generated_acceptance_scope()):
        issue = "the generated acceptance scope differs from the approved contract"
    if issue:
        return _generated_scope_pending(result, issue)
    result["acceptance_scope"] = generated_acceptance_scope()
    return result


def _stage_generated_source(root: Path, files: Mapping[str, str | bytes]) -> None:
    for path, content in files.items():
        target = root / PurePosixPath(path.replace("\\", "/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8", newline="")


def _generated_load_unavailable(reason: str) -> dict[str, Any]:
    return {
        "contract_version": "1.0", "status": "skipped", "passed": None,
        "skipped_reason": reason,
        "checks": [{
            "id": "app_runtime_load", "status": "skipped", "passed": None,
            "message": f"Contained AppLoader check unavailable: {reason}.",
            "details": {"blocking": True},
        }],
        "failed_tests": [], "warnings": [], "details": {},
    }


async def run_contained_generated_app_runtime_load(files: Mapping[str, str | bytes]) -> dict[str, Any]:
    """Collect AppLoader repair diagnostics in Docker; the smoke remains the authority."""
    files = dict(files)
    try:
        digests = _generated_source_digests(files)
        image_id = await asyncio.to_thread(_preflight_generated_image)
    except (ImportError, RuntimeError, UnicodeError, ValueError) as exc:
        return _generated_load_unavailable(str(exc) if not isinstance(exc, ImportError)
                                           else "fixed-local Docker validation is unavailable")

    from mozaiksai.core.adapters.docker_sandbox import DockerSandboxAdapter

    adapter = DockerSandboxAdapter(image=image_id, default_timeout_seconds=_GENERATED_LOAD_TIMEOUT_SECONDS + 30)
    session_id: str | None = None
    result: dict[str, Any] | None = None
    failure: str | None = None
    try:
        creation = asyncio.create_task(adapter.create_session(
            timeout_seconds=_GENERATED_LOAD_TIMEOUT_SECONDS + 30,
            metadata={"purpose": "app_runtime_diagnostic"},
            envs={"PYTHON_DOTENV_DISABLED": "1"},
        ))
        try:
            session = await asyncio.shield(creation)
        except BaseException:
            with CancelScope(shield=True):
                try:
                    created = await creation
                except Exception:
                    pass
                else:
                    await adapter.terminate_session(session_id=created.session_id)
            raise
        session_id = session.session_id
        staged_files: dict[str, str | bytes] = dict(files)
        await adapter.write_files(session_id=session_id, files=staged_files, cwd="/workspace/app")
        execution = await adapter.run_command(
            session_id=session_id,
            command=(
                "python -m factory_app.workflows.AppGenerator.tools.app_runtime_load_probe "
                "--app-root /workspace/app --output /workspace/app-runtime-load.json "
                "> /workspace/app-runtime-load.log 2>&1"
            ),
            cwd="/workspace", timeout_seconds=_GENERATED_LOAD_TIMEOUT_SECONDS,
        )
        if not execution.success:
            failure = "contained AppLoader worker did not complete"
        else:
            output = await adapter.run_command(
                session_id=session_id,
                command=f"head -c {_GENERATED_LOAD_RESULT_LIMIT + 1} /workspace/app-runtime-load.json",
                cwd="/workspace", timeout_seconds=10,
            )
            if not output.success or len(output.stdout.encode("utf-8")) > _GENERATED_LOAD_RESULT_LIMIT:
                failure = "contained AppLoader worker returned no bounded result"
            else:
                decoded = json.loads(output.stdout)
                if (not isinstance(decoded, dict) or decoded.get("contract_version") != "1.0"
                        or not isinstance(decoded.get("passed"), bool)
                        or not isinstance(decoded.get("checks"), list)
                        or not isinstance(decoded.get("failed_tests"), list)
                        or not isinstance(decoded.get("details"), dict)):
                    failure = "contained AppLoader worker returned an invalid result"
                else:
                    result = decoded
    except Exception as exc:
        logger.warning("APP_RUNTIME_LOAD_CONTAINMENT_FAILED: %s", type(exc).__name__)
        failure = "contained AppLoader worker could not complete"
    finally:
        if session_id is not None:
            with CancelScope(shield=True):
                try:
                    removed = await adapter.terminate_session(session_id=session_id)
                except Exception:
                    removed = False
            if not removed:
                failure = "contained AppLoader worker removal could not be confirmed"
    if failure or result is None:
        return _generated_load_unavailable(failure or "contained AppLoader worker returned no result")
    # This flag is host-owned: candidate Python can forge the diagnostic JSON,
    # but it cannot attest that the host removed its worker afterward.
    result["worker_containment_verified"] = True
    result["validator_image_id"] = image_id
    result["source_content_sha256"] = _source_content_sha256(digests)
    return result


async def run_contained_generated_app_runtime_smoke(files: Mapping[str, str | bytes]) -> dict[str, Any]:
    """Stage generated bytes only after image preflight, then use the external probe."""
    started = time.monotonic()
    files = dict(files)
    try:
        digests = _generated_source_digests(files)
        image_id = await asyncio.to_thread(_preflight_generated_image)
    except (ImportError, RuntimeError, UnicodeError, ValueError) as exc:
        reason = str(exc) if not isinstance(exc, ImportError) else "fixed-local Docker validation is unavailable"
        return _contained_unavailable(reason, started=started)
    try:
        with tempfile.TemporaryDirectory(prefix="mozaiks-generated-smoke-") as temporary:
            app_root = Path(temporary) / "app"
            _stage_generated_source(app_root, files)
            result = await run_contained_imported_app_runtime_smoke(
                app_root, expected_source_sha256=digests,
                image=image_id, expected_image_id=image_id,
            )
    except OSError:
        return _contained_unavailable("generated app source staging failed", started=started)
    return apply_generated_acceptance_scope(result, files, image_id)


def _redact(text: str, mongo_uri: str) -> str:
    return text.replace(mongo_uri, "<database uri>") if mongo_uri else text


def _events(stdout: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        if not line.startswith(_EVENT_PREFIX):
            continue
        try:
            event = json.loads(line[len(_EVENT_PREFIX):])
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _child_result(run: _ChildRun, *, mongo_uri: str, timeout_seconds: float, started: float) -> dict[str, Any]:
    events = _events(run.stdout)
    outcomes = [{key: value for key, value in event.items() if key not in {"event", "observer_nonce"}} for event in events
                if event.get("event") == "outcome"]
    done = next((event for event in reversed(events) if event.get("event") == "done"), None)
    activity = next((event for event in reversed(events) if event.get("event") in {"calling", "step"}), None)
    where, path = "", None
    if activity is not None and activity.get("event") == "calling":
        where = f" while {activity['module']}.{activity['action']} was running as user {activity['principal']}"
        path = f"modules/{activity['module']}/backend/service.py"
    elif activity is not None:
        where = f" during {activity['name']}"
    if run.timed_out:
        outcomes.append({
            "check": "smoke.timeout", "status": "failed", "path": path,
            "message": f"The runtime smoke was stopped at its {timeout_seconds:.0f}s limit{where}. Generated code "
                       "must not block or wait on unreachable services when its actions are called.",
        })
    elif done is None or (run.contained and run.returncode != 0):
        tail = " ".join(run.stderr.strip().splitlines()[-3:])[-600:]
        phase = "before finishing" if done is None else "after reporting completion"
        outcomes.append({
            "check": "smoke.process", "status": "failed", "path": path,
            "message": f"The runtime smoke process exited with code {run.returncode}{where} {phase}: "
                       f"{tail or 'no output'}",
        })
    if run.app_exited:
        outcomes.append({
            "check": "smoke.process", "status": "failed", "path": None,
            "message": "The imported app container exited before the external observer finished.",
        })
    if run.cleanup_failed:
        outcomes.append({
            "check": "smoke.cleanup", "status": "failed", "path": None,
            "message": "The contained runtime smoke could not confirm Docker container removal.",
        })
    if run.output_truncated:
        outcomes.append({
            "check": "smoke.output", "status": "failed", "path": None,
            "message": "The contained runtime smoke exceeded its bounded output limit.",
        })
    for outcome in outcomes:
        outcome["message"] = _redact(str(outcome.get("message") or ""), mongo_uri)
    return _summary(outcomes, done or {}, started=started)


# --------------------------------------------------------------------------- result records


@dataclass
class _Outcome:
    check: str
    passed: bool | None  # None: the check had nothing to act on and did not run
    message: str
    path: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "status": "not_run" if self.passed is None else "passed" if self.passed else "failed",
            "message": self.message,
            "path": self.path,
            **({"details": self.details} if self.details else {}),
        }


@dataclass(frozen=True)
class _Principal:
    label: str
    user_id: str
    token: str
    workspace_id: str | None
    extra_scopes: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    exact_roles: bool = False


@dataclass
class _Entity:
    module: str
    collection: dict[str, Any]
    entity: str
    id_field: str
    owner_field: str | None
    tenancy: str
    actions: dict[str, str]

    @property
    def label(self) -> str:
        return f"{self.module}.{self.collection.get('name')}"

    @property
    def lookup_field(self) -> str:
        from mozaiksai.core.workflow.generator_support.data_contract_fields import read_lookup_field

        return read_lookup_field(self.collection)


def _describe_exception(record: logging.LogRecord, app_root: Path) -> tuple[str | None, str | None]:
    """A captured exception as text plus the bundle-relative file it was raised in."""
    if not record.exc_info or not record.exc_info[1]:
        return None, None
    exc = record.exc_info[1]
    text = f"{type(exc).__name__}: {exc}"
    path = None
    root = str(app_root.resolve())
    for frame in reversed(traceback.extract_tb(record.exc_info[2])):
        filename = str(Path(frame.filename).resolve())
        if filename.startswith(root):
            path = PurePosixPath(Path(filename).relative_to(root)).as_posix()
            text += f" (at {path}:{frame.lineno})"
            break
    return text, path


class _SmokeCallMiddleware:
    """Contained app: bind the probe's call ID to the request while it runs."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        call = None
        if scope.get("type") == "http":
            for key, value in scope.get("headers") or ():
                if key == _SMOKE_CALL_HEADER.encode("ascii"):
                    candidate = value.decode("latin-1")
                    call = candidate if _SMOKE_CALL_ID.fullmatch(candidate) else None
                    break
        token = _SMOKE_CALL.set(call)
        try:
            await self.app(scope, receive, send)
        finally:
            _SMOKE_CALL.reset(token)


class _ServedExceptionCapture(logging.Handler):
    """Contained app: the latest action exception per probe call, bounded."""

    def __init__(self, app_root: Path) -> None:
        super().__init__(logging.WARNING)
        self.app_root = app_root
        self.by_call: OrderedDict[str, tuple[str, str | None]] = OrderedDict()

    def emit(self, record: logging.LogRecord) -> None:
        call = _SMOKE_CALL.get()
        if call is None:
            return
        text, path = _describe_exception(record, self.app_root)
        if text is None:
            return
        self.by_call[call] = (text, path)
        self.by_call.move_to_end(call)
        while len(self.by_call) > _SERVED_EXCEPTION_CALLS:
            self.by_call.popitem(last=False)


class _RunLogCapture(logging.Handler):
    """Keep the runtime's warning and error records (the child runs one smoke)."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _skipped(reason: str, *, started: float) -> dict[str, Any]:
    message = f"Runtime smoke skipped: {reason}. Boot, two-user CRUD and entitlement checks did not run."
    return {
        "contract_version": SMOKE_CONTRACT_VERSION,
        "status": "skipped",
        "passed": None,
        "skipped_reason": reason,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "results": [],
        "checks": [{
            "id": "app_runtime_smoke",
            "passed": None,
            "status": "skipped",
            "message": message,
            "details": {"status": "skipped", "skipped_reason": reason, "blocking": False},
        }],
        "failed_tests": [],
        "warnings": [message],
    }


def _contained_unavailable(reason: str, *, started: float) -> dict[str, Any]:
    result = _skipped(reason, started=started)
    result["checks"][0]["details"]["blocking"] = True
    return result


def _imported_observer_scope(result: dict[str, Any]) -> dict[str, Any]:
    # A rejected ctx.emit leaves no HTTP or Mongo trace. A's in-process
    # rejection list cannot be evidence for the separate trusted observer.
    result["observer_unverified_checks"] = ["event_rejection"]
    return result


# --------------------------------------------------------------------------- the run


class _SmokeRun:
    def __init__(self, app_root: Path, client: Any, database_name: str, emit: Callable[..., None]) -> None:
        self.app_root = app_root
        self.client = client
        self.database_name = database_name
        self.emit = emit
        self.outcomes: list[_Outcome] = []
        self.capture = _RunLogCapture()
        self.app: Any = None
        self.load: Any = None
        self.app_id = "mozaiks-runtime-smoke"
        self.scopes: list[str] = []
        self.principals: dict[str, _Principal] = {}
        self.events: list[str] = []
        self.http: Any = None
        self.workspace_claims = False
        # The latest request's attribution: the exception file a 5xx named, and
        # the principal the request was sent as after role and scope selection.
        self.last_exception_path: str | None = None
        self.last_principal: _Principal | None = None
        self.permission_denials: set[tuple[str, str]] = set()
        self.role_denials_checked: set[tuple[str, str]] = set()
        self.role_successes: set[tuple[str, str]] = set()
        self.role_responses: dict[tuple[str, str], str] = {}
        self.fixtures: dict[tuple[str, str], Any] = {}
        # (module, action, rejection) for every emitted event the runtime rejected.
        self.rejected_events: list[tuple[str, str, Any]] = []
        self.reported_rejections: set[tuple[str, str, str, str, str]] = set()
        self.external_server = False
        self.served_exceptions: _ServedExceptionCapture | None = None
        self.external_probe = False
        self.probe_nonce = ""

    @property
    def database(self) -> Any:
        return self.client[self.database_name]

    def record(self, check: str, passed: bool, message: str, *, path: str | None = None, **details: Any) -> bool:
        outcome = _Outcome(check, passed, message, path, details)
        self.outcomes.append(outcome)
        self.emit("outcome", **outcome.to_dict())
        return passed

    def record_positive_failure(
        self, check: str, message: str, *, module: str, action: str, status: int | None, path: str,
        fixture_can_change: bool = True,
    ) -> None:
        """Resolve unproven inputs before asking implementation repair to alter behavior.

        ``fixture_can_change`` is False only when this probe's own evidence
        shows that no fixture or setup could change the request (see
        _owner_get_miss). It never carries over to another probe or actor.
        """
        declared = (module, action) in self.fixtures
        needs_inputs = not declared and status in {400, 403, 404} and fixture_can_change
        fixture_path = f"modules/{module}/contracts/fixtures.yaml"
        if needs_inputs:
            message += (
                f" No declared fixture supplied this positive probe's inputs or actor for {module}.{action}. "
                f"Add that action's valid inputs, exact roles and any prerequisite calls in {fixture_path}; "
                "preserve the admitted action schema, authorization and business rules. "
                "This rejection does not establish an implementation defect."
            )
        self.record(
            check, False, message, path=fixture_path if needs_inputs else path,
            input_provenance={"source": "declared_fixture" if declared else "observer_default",
                              "module": module, "action": action, "http_status": status,
                              "fixture_input_required": needs_inputs},
        )

    def not_run(self, check: str, reason: str) -> None:
        outcome = _Outcome(check, None, f"Not run: {reason}")
        self.outcomes.append(outcome)
        self.emit("outcome", **outcome.to_dict())

    def step(self, name: str) -> None:
        self.emit("step", name=name)

    async def record_event(self, event_type: str, envelope: dict[str, Any]) -> None:
        self.events.append(str(event_type))

    def principal(self, label: str) -> _Principal:
        if label not in self.principals:
            slug = "".join(char if char.isalnum() else "-" for char in label.lower()).strip("-")
            self.principals[label] = _Principal(
                label=label,
                user_id=f"smoke-{slug}",
                token=f"smoke-{slug}-{uuid4().hex}",
                workspace_id=f"smoke-workspace-{slug}" if self.workspace_claims else None,
            )
        return self.principals[label]

    # ---------------------------------------------------------------- failure detail

    def _exception_detail(self, since: int) -> tuple[str | None, str | None]:
        """The last captured action exception after ``since``: text and bundle-relative file."""
        for record in reversed(self.capture.records[since:]):
            text, path = _describe_exception(record, self.app_root)
            if text is not None:
                return text, path
        return None, None

    async def _served_exception_detail(self, call: str) -> tuple[str | None, str | None]:
        """Ask the contained app which exception its runtime logged for this call.

        In contained mode the app's logs stay in its own container, so the probe
        cannot read them directly; the call ID it sent identifies the request.
        """
        try:
            response = await asyncio.wait_for(
                self.http.get("/__mozaiks_smoke_exception", params={"call": call}),
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
            body = response.json() if response.status_code == 200 else None
        except (HTTPError, OSError, TimeoutError, TimeoutException, ValueError):
            return None, None
        if not isinstance(body, dict) or not isinstance(body.get("text"), str) or not body["text"].strip():
            return None, None
        exception = " ".join(body["text"].split())[:_SERVED_EXCEPTION_LIMIT]
        path = body.get("path")
        if (not isinstance(path, str) or not _BUNDLE_FILE_PATH.fullmatch(path)
                or ".." in PurePosixPath(path).parts):
            path = None
        return exception, path

    def _with_scopes(self, principal: _Principal, scopes: list[str]) -> _Principal:
        label = f"{principal.label} +{','.join(scopes)}"
        if label not in self.principals:
            self.principals[label] = _Principal(
                label=label, user_id=principal.user_id, token=f"{principal.token}-{uuid4().hex[:8]}",
                workspace_id=principal.workspace_id, extra_scopes=tuple(scopes), roles=principal.roles,
            )
        return self.principals[label]

    def role_grants(self) -> dict[str, set[str]]:
        contract = getattr(self.load, "auth_contract", None)
        return {role.id: set(role.permissions) for role in contract.authorization.roles} if contract else {}

    def _with_action_roles(self, principal: _Principal, required: list[str]) -> _Principal:
        if principal.exact_roles:
            return principal
        missing = set(required) - set(self.scopes) - set(principal.extra_scopes)
        held = set(principal.roles)
        for role, grants in sorted(self.role_grants().items()):
            if missing & grants:
                held.add(role)
                missing -= grants
        if not held or held == set(principal.roles):
            return principal
        roles = tuple(sorted(held))
        label = f"{principal.label} roles={','.join(roles)}"
        if label not in self.principals:
            self.principals[label] = replace(principal, label=label, roles=roles,
                                             token=f"{principal.token}-{uuid4().hex[:8]}")
        return self.principals[label]

    async def _data_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Declared app records only; audit records and request metrics are not app mutations."""
        from mozaiksai.core.runtime.persistence import MongoPersistenceContext
        from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections

        names = MongoPersistenceContext(app_id=self.app_id, database_name=self.database_name,
                                        client=self.client, data_contract=self.load.data_contract)
        collections = {
            names.collection_name(owner, str(collection["name"]))
            for owner, _kind, collection in iter_data_contract_collections(
                self.load.data_contract, require_complete_ownership=False,
            )
        }
        return {name: await self.database[name].find({}).sort("_id", 1).to_list(length=None)
                for name in sorted(collections)}

    async def _deny_roleless(
        self, method: str, module: str, action: str, principal: _Principal, params: dict[str, Any],
    ) -> None:
        key = (module, action)
        self.role_denials_checked.add(key)
        label = f"{principal.label} without roles for {module}.{action}"
        ordinary = replace(principal, label=label, roles=(), extra_scopes=(),
                           token=f"smoke-roleless-{uuid4().hex}")
        self.principals[label] = ordinary
        before = await self._data_snapshot()
        status, body, summary = await self._request(method, module, action, ordinary, params)
        after = await self._data_snapshot()
        detail = body.get("detail") if isinstance(body, dict) else None
        denied = status == 403 and isinstance(detail, dict) and detail.get("error_code") == "PERMISSION_DENIED"
        unchanged = before == after
        self.record(
            f"role.{module}.{action}.non_holder_denied", denied and unchanged,
            f"Same user and workspace without roles: {summary}; declared app records "
            f"{'unchanged' if unchanged else 'CHANGED'}.",
            path=None if denied and unchanged else f"modules/{module}/module.yaml",
            user_id=ordinary.user_id, roles=[], records_unchanged=unchanged, method=method,
        )

    async def call(
        self, method: str, module: str, action: str, principal: _Principal, params: dict[str, Any],
    ) -> tuple[int, Any, str]:
        """Call one module action as ``principal``; return status, JSON body and a one-line summary.

        Declared role grants produce explicit role-bearing callers, with a
        role-less denial checked against unchanged storage. A permission that
        config/auth.yaml never grants is recorded once per action as its
        own failure, and the call is repeated for the same user with exactly
        the missing permissions granted, so the defects behind the permission
        wall are reported in the same pass.
        """
        loaded = next((item for item in self.load.modules if item.name == module), None)
        required = list((loaded.action_permissions_map.get(action) or []) if loaded is not None else [])
        role_permissions = set().union(*self.role_grants().values())
        missing = [item for item in required if item not in set(self.scopes) | role_permissions]
        principal = self._with_action_roles(principal, required)
        role_protected = bool((set(required) - set(self.scopes)) & role_permissions)
        if role_protected and (module, action) not in self.role_denials_checked:
            await self._deny_roleless(method, module, action, principal, params)
        if missing and not principal.exact_roles and (module, action) in self.permission_denials:
            principal = self._with_scopes(principal, missing)
        status, body, summary = await self._request(method, module, action, principal, params)
        if role_protected and not principal.extra_scopes:
            self.role_responses[(module, action)] = summary
            if 200 <= status < 300 and (module, action) not in self.role_successes:
                self.role_successes.add((module, action))
                self.record(f"role.{module}.{action}.holder_allowed", True,
                            f"Role-bearing principal executed {module}.{action}: {summary}.",
                            user_id=principal.user_id, roles=list(principal.roles), method=method)
        if missing and not principal.exact_roles and status == 403 and (module, action) not in self.permission_denials:
            self.permission_denials.add((module, action))
            self.record(
                f"permission.{module}.{action}", False,
                f"{module}.{action} requires permissions {missing} that no signed-in user holds: config/auth.yaml "
                f"grants token scopes {self.scopes} and no declared role grants the missing permissions ({summary}). "
                "The remaining checks repeat such calls with those permissions granted to test the action itself.",
                path=f"modules/{module}/module.yaml",
            )
            status, body, summary = await self._request(method, module, action, self._with_scopes(principal, missing), params)
        return status, body, summary

    def _record_rejected_event(self, module: str, action: str, principal: _Principal, rejection: Any) -> None:
        """An emitted event the runtime rejected fails its own check, once per action, event and reason.

        The action's response cannot show it: the runtime reports an action
        whose handler completed as succeeded and only names the rejected event
        on the dispatch result. No reaction or notification runs for it.
        """
        key = (module, action, rejection.event_type, rejection.category, rejection.reason)
        if key in self.reported_rejections:
            return
        self.reported_rejections.add(key)
        if rejection.category == "undeclared":
            problem = f"which {module}.{action} does not declare in its module.yaml emits"
            path = f"modules/{module}/module.yaml"
        elif rejection.category == "schema_invalid":
            problem = f"whose payload_schema in contracts/events.yaml cannot be evaluated ({rejection.reason})"
            path = f"modules/{module}/contracts/events.yaml"
        else:
            problem = (f"whose payload does not satisfy the payload_schema contracts/events.yaml declares for it "
                       f"(at {rejection.schema_path}: {rejection.reason})")
            path = f"modules/{module}/backend/service.py"
        self.record(
            f"event.{module}.{action}.{rejection.event_type}", False,
            f"{module}.{action} as user {principal.label} emitted {rejection.event_type} (event {rejection.event_id}) "
            f"{problem}. The runtime did not dispatch it, so no reaction or notification ran for it, although the "
            "action itself succeeded.",
            path=path,
        )

    async def _request(
        self, method: str, module: str, action: str, principal: _Principal, params: dict[str, Any],
    ) -> tuple[int, Any, str]:
        # Attribution belongs to this request alone. A timeout returns before any
        # exception lookup, and must not inherit the file an earlier 5xx named.
        self.last_exception_path = None
        self.last_principal = principal
        since = len(self.capture.records)
        rejected_since = len(self.rejected_events)
        self.emit("calling", module=module, action=action, principal=principal.label, method=method)
        url = f"/api/modules/{module}/{action}"
        headers = {"Authorization": f"Bearer {principal.token}"}
        call = uuid4().hex
        if self.external_probe:
            headers[_SMOKE_CALL_HEADER] = call
            assertion = {
                "nonce": self.probe_nonce, "user_id": principal.user_id,
                "workspace_id": principal.workspace_id, "label": principal.label,
                "extra_scopes": list(principal.extra_scopes),
                "roles": list(principal.roles),
            }
            headers["X-Mozaiks-Smoke-Principal"] = base64.urlsafe_b64encode(
                json.dumps(assertion, separators=(",", ":")).encode("utf-8")
            ).decode("ascii")
        try:
            if method == "GET":
                request = self.http.get(url, params={key: str(value) for key, value in params.items()}, headers=headers)
            else:
                request = self.http.post(url, json=params, headers=headers)
            response = await asyncio.wait_for(request, timeout=_REQUEST_TIMEOUT_SECONDS)
        except (TimeoutError, TimeoutException):
            return 0, None, f"no response within {_REQUEST_TIMEOUT_SECONDS:.0f}s"
        finally:
            for rejected_module, rejected_action, rejection in self.rejected_events[rejected_since:]:
                self._record_rejected_event(rejected_module, rejected_action, principal, rejection)
        try:
            body = response.json()
        except ValueError:
            body = response.text[:300]
        summary = f"{response.status_code}"
        detail = body.get("detail") if isinstance(body, dict) else None
        if isinstance(detail, dict):
            summary += f" {detail.get('error_code') or ''}: {detail.get('error') or ''}".rstrip(": ")
        elif isinstance(detail, str):
            summary += f": {detail}"
        elif isinstance(detail, list) and detail and isinstance(detail[0], Mapping):
            summary += f": {detail[0].get('msg')} at {detail[0].get('loc')}"
        if response.status_code >= 500:
            if self.external_probe:
                exception, self.last_exception_path = await self._served_exception_detail(call)
            else:
                exception, self.last_exception_path = self._exception_detail(since)
            if exception:
                summary += f"; {exception}"
        return response.status_code, body, summary


# --------------------------------------------------------------------------- composition


def _app_id(load: Any) -> str:
    contract = load.data_contract or {}
    config = getattr(load.definition, "config", None) or {}
    return str(contract.get("app_id") or config.get("appId") or config.get("app_id") or "mozaiks-runtime-smoke")


def _declared_extensions(modules: list[Any], kind: str) -> list[tuple[str, str]]:
    declared: list[tuple[str, str]] = []
    for module in modules:
        manifests = getattr(module, "manifests", None)
        extensions = getattr(manifests, "runtime_extensions", None) if manifests is not None else None
        for extension in getattr(extensions, "extensions", None) or []:
            if extension.kind == kind:
                declared.append((module.name, extension.entrypoint))
    return declared


def _alias_collection_name(alias: str, contract: Mapping[str, Any] | None) -> str:
    from mozaiksai.core.runtime.persistence.app_data import collection_name_for_alias

    return collection_name_for_alias(alias, contract=contract or {})


def _load_fixtures(run: _SmokeRun) -> None:
    from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import (
        load_module_smoke_fixtures,
    )

    files = {relative.as_posix(): (run.app_root / relative).read_bytes()
             for relative in _probe_plan_paths(run.app_root) if (run.app_root / relative).is_file()}
    run.fixtures = load_module_smoke_fixtures(files)


async def _boot(run: _SmokeRun, initial_environment: set[str]) -> bool:
    """Compose the generated app the way the platform host does. False when nothing can be called."""
    from httpx import ASGITransport, AsyncClient

    from mozaiksai.core.audit.audit_logger import AuditLogger, AuditRecord
    from mozaiksai.core.auth import optional_user
    from mozaiksai.core.auth.dependencies import UserPrincipal
    from mozaiksai.core.runtime.app.entitlements import ConfiguredEntitlementAdapter
    from mozaiksai.core.runtime.app.loader import AppLoader
    from mozaiksai.core.runtime.composition.executor_registry import ExecutorRegistry
    from mozaiksai.core.runtime.composition.extensions import mount_module_routers
    from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor
    from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
    from mozaiksai.core.runtime.persistence import (
        MongoPersistenceContext,
        PersistencePrincipal,
        apply_data_migrations,
        apply_database_indexes,
        load_data_migrations,
    )
    from mozaiksai.core.workflow.generator_support.module_write_actions import auth_contract_scopes
    from mozaiksai.hosts.routers import modules as module_router

    gained = sorted(set(os.environ) - initial_environment)
    if gained:
        run.record(
            "smoke.environment", False,
            f"Loading the Mozaiks runtime added environment variables {gained} to the smoke process (a .env "
            "file was read), so generated code was not run: it must never see host configuration.",
        )
        return False
    run.step("boot.app_load")
    try:
        load = await asyncio.wait_for(AppLoader.load(str(run.app_root)), timeout=_STEP_TIMEOUT_SECONDS)
    except Exception as exc:
        message = str(exc).replace(str(run.app_root), "app")
        run.record("boot.app_load", False, f"AppLoader.load() failed, so the app cannot start: {message}")
        return False
    run.load = load
    run.app_id = _app_id(load)
    try:
        _load_fixtures(run)
    except ValueError as exc:
        run.record("fixtures.contract", False, f"Runtime fixture contract is invalid: {exc}")
        return False
    if load.failed_module_names:
        for name in sorted(load.failed_module_names):
            error = (load.module_load_errors.get(name) or "module failed to load").replace(str(run.app_root), "app")
            run.record(
                "boot.app_load", False,
                f"Module {name!r} failed to load at startup; every call to it returns 503: {error}",
                path=load.module_load_error_paths.get(name),
            )
    else:
        run.record("boot.app_load", True, f"AppLoader loaded {len(load.modules)} module(s).")

    contract = load.data_contract
    from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections

    run.workspace_claims = any(
        collection.get("tenancy") == "per_workspace"
        for _owner, _kind, collection in iter_data_contract_collections(contract, require_complete_ownership=False)
    )

    def persistence() -> Any:
        return MongoPersistenceContext(app_id=run.app_id, database_name=run.database_name, client=run.client)

    if contract:
        run.step("boot.indexes")
        try:
            result = await asyncio.wait_for(
                apply_database_indexes(contract, app_id=run.app_id, persistence=persistence()),
                timeout=_STEP_TIMEOUT_SECONDS,
            )
            run.record("boot.indexes", True, f"{result.verified} declared index(es) created and verified.")
        except Exception as exc:
            run.record(
                "boot.indexes", False,
                f"Declared database indexes could not be applied, so the platform host refuses to start "
                f"with persistence enabled: {exc}",
                path="data/contract.json",
            )
    run.step("boot.migrations")
    try:
        migrations = load_data_migrations(run.app_root)
        if migrations:
            count = await asyncio.wait_for(
                apply_data_migrations(
                    app_id=run.app_id, migrations=migrations, persistence=persistence(),
                    history_client=run.client, history_database=run.database_name,
                ),
                timeout=_STEP_TIMEOUT_SECONDS,
            )
            run.record("boot.migrations", True, f"{count} data migration(s) applied.")
    except Exception as exc:
        run.record(
            "boot.migrations", False,
            f"Data migrations could not be applied at startup: {exc}",
            path="data/migrations/*.json",
        )

    class _RecordingAuditLogger(AuditLogger):
        def __init__(self) -> None:
            super().__init__()
            self.records: list[AuditRecord] = []

        async def log(self, record: AuditRecord) -> None:
            self.records.append(record)

    def alias_collection(alias: str) -> Any:
        return run.database[_alias_collection_name(alias, contract)]

    class _ObservedModuleExecutor(ModuleExecutor):
        """Keeps the events each dispatch rejected; the HTTP response carries only the action's data."""

        async def execute(self, request: Any, context: Any = None) -> Any:
            result = await super().execute(request, context)
            run.rejected_events.extend((request.module, request.action, item) for item in result.rejected_events)
            return result

    hooks = PlatformHookRegistry()
    executor = _ObservedModuleExecutor(
        event_emitter=run.record_event,
        entitlement_checker=(
            ConfiguredEntitlementAdapter(config=load.subscriptions_config, collection_resolver=alias_collection)
            if load.subscriptions_config is not None else None
        ),
        data_contract=contract,
        platform_hooks=hooks,
        audit_logger=_RecordingAuditLogger(),
        persistence_database=run.database_name,
        persistence_client=run.client,
    )
    for loaded_module in load.modules:
        executor.register_loaded_module(loaded_module)
    registry = ExecutorRegistry()
    registry.register(executor)

    app = FastAPI()
    if run.external_server:
        app.add_middleware(_SmokeCallMiddleware)
    app.state.loaded_app_id = run.app_id
    app.state.executor_registry = registry
    app.state.module_action_surfaces = {module.name: module.action_api_surface_map for module in load.modules}
    app.state.failed_module_names = sorted(load.failed_module_names)
    app.state.data_contract = contract
    app.state.auth_contract = load.auth_contract
    app.state.app_admin_emails = tuple(load.definition.config.get("admins") or ())
    app.include_router(module_router.router)
    auth_yaml = run.app_root / "config" / "auth.yaml"
    run.scopes = sorted(auth_contract_scopes(
        {"config/auth.yaml": auth_yaml.read_text(encoding="utf-8")} if auth_yaml.is_file() else {},
        include_role_grants=False,
    ))

    async def resolve_principal(request: Request) -> UserPrincipal | None:
        principal: _Principal | None
        if run.external_server:
            encoded = request.headers.get("x-mozaiks-smoke-principal") or ""
            if not encoded or len(encoded) > 4096:
                return None
            try:
                data = json.loads(base64.urlsafe_b64decode(encoded).decode("utf-8"))
                if (not isinstance(data, dict) or data.get("nonce") != run.probe_nonce
                        or not isinstance(data.get("user_id"), str)
                        or not isinstance(data.get("label"), str)
                        or not isinstance(data.get("extra_scopes"), list)
                        or not all(isinstance(scope, str) for scope in data["extra_scopes"])
                        or not isinstance(data.get("roles"), list)
                        or not all(isinstance(role, str) and role in run.role_grants() for role in data["roles"])
                        or data.get("workspace_id") is not None
                        and not isinstance(data["workspace_id"], str)):
                    return None
                principal = _Principal(data["label"], data["user_id"], "",
                                       data.get("workspace_id"), tuple(data["extra_scopes"]), tuple(data["roles"]))
            except (ValueError, UnicodeError):
                return None
        else:
            header = request.headers.get("authorization") or ""
            token = header[7:].strip() if header.lower().startswith("bearer ") else ""
            principal = next((item for item in run.principals.values() if item.token == token), None)
        if principal is None:
            return None
        return UserPrincipal(
            user_id=principal.user_id, email=None, name=principal.label, roles=list(principal.roles),
            scopes=[*run.scopes, *principal.extra_scopes],
            raw_claims={"sub": principal.user_id, "app_id": run.app_id}, provider="runtime_smoke",
            app_id=run.app_id, workspace_id=principal.workspace_id, auth_provenance="token_validated",
        )

    def authenticated_persistence_principal(principal: UserPrincipal | None) -> PersistencePrincipal | None:
        if principal is None:
            return None
        return PersistencePrincipal(user_id=principal.user_id, workspace_id=principal.workspace_id)

    environment = module_router.ModuleDispatchEnvironment(
        authentication_enabled=True,
        platform_hooks=hooks,
        record_invocation=lambda **_: None,
        persistence_principal=authenticated_persistence_principal,
    )
    app.dependency_overrides[optional_user] = resolve_principal
    app.dependency_overrides[module_router.module_dispatch_environment] = lambda: environment
    if run.external_server:
        @app.get("/__mozaiks_smoke_ready")
        async def smoke_ready() -> dict[str, Any]:
            return {
                "app_id": run.app_id,
                "modules": sorted(module.name for module in load.modules),
                "failed_modules": sorted(load.failed_module_names),
            }

        @app.get("/__mozaiks_smoke_exception")
        async def smoke_exception(call: str) -> dict[str, Any]:
            served = run.served_exceptions
            detail = served.by_call.get(call) if served is not None and _SMOKE_CALL_ID.fullmatch(call) else None
            return {"text": detail[0], "path": detail[1]} if detail else {"text": None, "path": None}

    declared_routers = _declared_extensions(load.modules, "api_router")
    if declared_routers:
        since = len(run.capture.records)
        mounted = mount_module_routers(app, load.modules)
        if mounted < len(declared_routers):
            failures = [record.getMessage() for record in run.capture.records[since:]
                        if "MODULE_EXTENSIONS" in record.getMessage()]
            run.record(
                "boot.runtime_extensions", False,
                f"{len(declared_routers) - mounted} of {len(declared_routers)} declared api_router "
                f"extension(s) did not mount: {'; '.join(failures) or 'no router returned'}",
                path=f"modules/{declared_routers[0][0]}/runtime_extensions.yaml",
            )
        else:
            run.record("boot.runtime_extensions", True, f"{mounted} api_router extension(s) mounted.")
    declared_services = _declared_extensions(load.modules, "startup_service")
    if declared_services:
        modules = sorted({name for name, _ in declared_services})
        run.not_run(
            "boot.startup_services",
            f"{len(declared_services)} startup_service extension(s) declared by {modules} are not started. They "
            "run outside module dispatch with their own clients, so the smoke cannot keep them inside its "
            "disposable database; only the deployed app starts them.",
        )

    run.app = app
    run.http = AsyncClient(transport=ASGITransport(app=app), base_url="http://runtime-smoke")
    return bool(load.modules)


# --------------------------------------------------------------------------- synthetic inputs


def _schema_type(schema: Mapping[str, Any]) -> str | None:
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((item for item in kind if item != "null"), None)
    return kind if isinstance(kind, str) else None


def _input_schema(module: Any, action: str) -> dict[str, Any]:
    schemas = module.action_schemas_map.get(action) or {}
    schema = schemas.get("input") if isinstance(schemas, Mapping) else None
    return dict(schema) if isinstance(schema, Mapping) else {}


def _output_schema(module: Any, action: str) -> dict[str, Any]:
    schemas = module.action_schemas_map.get(action) or {}
    schema = schemas.get("output") if isinstance(schemas, Mapping) else None
    return dict(schema) if isinstance(schema, Mapping) else {}


def _properties(schema: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return {}
    return {str(name): prop if isinstance(prop, Mapping) else {} for name, prop in properties.items()}


def _fields(entity: _Entity) -> dict[str, Mapping[str, Any]]:
    return {str(item.get("name")): item for item in entity.collection.get("fields") or [] if isinstance(item, Mapping)}


def _enum(prop: Mapping[str, Any], contract_field: Mapping[str, Any] | None) -> list[Any]:
    values = (contract_field or {}).get("enum") or prop.get("enum") or []
    return [item for item in values if item is not None]


def _kind(prop: Mapping[str, Any], contract_field: Mapping[str, Any] | None) -> str | None:
    kind = (contract_field or {}).get("type")
    return kind if isinstance(kind, str) else _schema_type(prop)


def _synthetic_value(name: str, prop: Mapping[str, Any], contract_field: Mapping[str, Any] | None,
                     label: str = "") -> Any:
    """A valid value for one declared input: the first enum value, else one fixed value per type."""
    enum = _enum(prop, contract_field)
    if enum:
        return enum[0]
    kind = _kind(prop, contract_field)
    if kind == "datetime" or prop.get("format") == "date-time":
        return "2026-01-15T12:00:00+00:00"
    fixed: dict[str | None, Any] = {"date": "2026-01-15", "integer": 1, "number": 1, "boolean": True, "array": [], "object": {}}
    return fixed[kind] if kind in fixed else f"smoke {name}{label}"


def _required_params(
    schema: Mapping[str, Any], fields: Mapping[str, Mapping[str, Any]], *, label: str = "",
) -> dict[str, Any]:
    properties = _properties(schema)
    return {
        str(name): _synthetic_value(str(name), properties.get(str(name), {}), fields.get(str(name)), label)
        for name in schema.get("required") or []
    }


def _fixture_principal(run: _SmokeRun, principal: _Principal, roles: list[str], label: str) -> _Principal:
    """Use exactly the validated held roles, preserving the observer's actor identity."""
    name = f"{principal.label} fixture {label} roles={','.join(sorted(roles))}"
    if name not in run.principals:
        run.principals[name] = replace(principal, label=name, roles=tuple(sorted(roles)), exact_roles=True,
                                       token=f"smoke-fixture-{uuid4().hex}")
    return run.principals[name]


def _validate_fixture_input(module: Any, action: str, params: dict[str, Any]) -> None:
    from jsonschema import Draft7Validator

    errors = list(Draft7Validator(_input_schema(module, action)).iter_errors(params))
    if errors:
        locations = sorted({".".join(map(str, error.absolute_path)) or "<request>" for error in errors})
        raise ValueError(f"{module.name}.{action} fixture inputs violate the declared schema at {locations}")


async def _prepare_action_inputs(
    run: _SmokeRun, module: Any, action: str, principal: _Principal, defaults: dict[str, Any], *,
    record: Mapping[str, Any] | None = None, identity: Mapping[str, Any] | None = None,
) -> tuple[_Principal, dict[str, Any]] | None:
    """Resolve bounded prerequisites; failure never falls back to invented business inputs."""
    fixture = getattr(run, "fixtures", {}).get((module.name, action))
    if fixture is None:
        return principal, defaults
    from bson import ObjectId

    from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import (
        resolve_fixture_params,
    )

    # The observer reads Mongo directly. Bind exactly the string identity
    # returned to callers by generated record serializers, including in setup.
    if record is not None and isinstance(record.get("_id"), ObjectId):
        record = {**record, "_id": str(record["_id"])}
    responses: dict[str, Any] = {}
    now = datetime.now(UTC)
    modules = {item.name: item for item in run.load.modules}
    path = f"modules/{module.name}/contracts/fixtures.yaml"
    try:
        record_bindings = [binding for step in fixture.setup for binding in step.params
                           if binding.source == "record"]
        if record_bindings and (record is None or not identity
                                or any(binding.record_field not in record for binding in record_bindings)
                                or any(record.get(name) != value for name, value in identity.items())):
            raise ValueError("setup requires the observer's existing canonical update/delete target record")
        for step in fixture.setup:
            step_module = modules[step.module]
            params = resolve_fixture_params(step.params, responses=responses, actor_subject=principal.user_id,
                                            record=record, now=now)
            _validate_fixture_input(step_module, step.action, params)
            actor = _fixture_principal(run, principal, step.roles, f"{module.name}.{action}/{step.id}")
            # Setup is input preparation, never independent proof that this target action works.
            status, body, summary = await run._request("POST", step.module, step.action, actor, params)
            if not 200 <= status < 300:
                raise ValueError(f"setup {step.id}: {step.module}.{step.action} required 2xx, got {summary}")
            responses[step.id] = body
        params = resolve_fixture_params(fixture.params, responses=responses, actor_subject=principal.user_id,
                                        record=record, now=now)
        _validate_fixture_input(module, action, params)
        if identity and any(params.get(name) != value for name, value in identity.items()):
            raise ValueError("fixture must target the observer's actual record, not a replacement record")
        actor = _fixture_principal(run, principal, fixture.roles, f"{module.name}.{action}/target")
        return actor, params
    except ValueError as exc:
        run.record(f"fixture.{module.name}.{action}", False, str(exc), path=path)
        return None


def _stored_field_matches_input(
    stored: Any, supplied: Any, field: Mapping[str, Any], request: Mapping[str, Any],
) -> bool:
    """Compare declared temporal values with Mongo's UTC/millisecond representation."""
    kind = field.get("type")
    if kind not in {"date", "datetime"}:
        return bool(stored == supplied)
    if stored is None or supplied is None:
        return stored is supplied
    if not isinstance(supplied, str):
        return False
    try:
        if kind == "date":
            expected_date = date.fromisoformat(supplied)
            if isinstance(stored, datetime):
                moment = stored.replace(tzinfo=UTC) if stored.tzinfo is None else stored.astimezone(UTC)
                if any((moment.hour, moment.minute, moment.second, moment.microsecond)):
                    return False
                return moment.date() == expected_date
            observed_date = date.fromisoformat(stored) if isinstance(stored, str) else stored
            return isinstance(observed_date, date) and observed_date == expected_date
        expected = datetime.fromisoformat(supplied)
        observed = datetime.fromisoformat(stored) if isinstance(stored, str) else stored
        if not isinstance(observed, datetime):
            return False
        if request.get("format") == "date-time" and (
            expected.tzinfo is None or (isinstance(stored, str) and observed.tzinfo is None)
        ):
            return False
        expected = expected.replace(tzinfo=UTC) if expected.tzinfo is None else expected.astimezone(UTC)
        observed = observed.replace(tzinfo=UTC) if observed.tzinfo is None else observed.astimezone(UTC)
        if isinstance(stored, datetime):
            # BSON datetime values retain milliseconds, unlike stored ISO strings.
            expected = expected.replace(microsecond=expected.microsecond // 1000 * 1000)
        return observed == expected
    except (TypeError, ValueError, OverflowError):
        return False


def _changed_value(current: Any, prop: Mapping[str, Any], contract_field: Mapping[str, Any] | None, label: str) -> Any:
    enum = _enum(prop, contract_field)
    if enum:
        return next((item for item in enum if item != current), None)
    kind = _kind(prop, contract_field)
    if kind == "string":
        return f"updated by {label}"
    if kind == "boolean":
        return not bool(current)
    if kind in {"integer", "number"}:
        return (current if isinstance(current, (int, float)) else 0) + 1
    return None


def _update_field(update_schema: Mapping[str, Any], entity: _Entity) -> str | None:
    """The first writable field whose change is observable: free text, then enum, boolean, number."""
    fields = _fields(entity)
    ranked: list[tuple[int, int, str]] = []
    for index, (name, prop) in enumerate(_properties(update_schema).items()):
        if name in {entity.id_field, entity.owner_field}:
            continue
        enum, kind = _enum(prop, fields.get(name)), _kind(prop, fields.get(name))
        rank = (
            0 if kind == "string" and not enum else
            1 if len(enum) > 1 else
            2 if kind == "boolean" else
            3 if kind in {"integer", "number"} else None
        )
        if rank is not None:
            ranked.append((rank, index, name))
    return min(ranked)[2] if ranked else None


# --------------------------------------------------------------------------- contract derivations


def _contract_entities(run: _SmokeRun, *, include_without_create: bool = False) -> list[_Entity]:
    from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections
    from mozaiksai.core.workflow.generator_support.data_contract_fields import record_id_field
    from mozaiksai.core.workflow.generator_support.module_action_inventory import (
        canonical_read_action_id,
        canonical_write_action_id,
    )

    modules = {module.name: module for module in run.load.modules}
    entities: list[_Entity] = []
    for owner, kind, collection in iter_data_contract_collections(run.load.data_contract, require_complete_ownership=False):
        module = modules.get(owner)
        if kind != "module" or module is None:
            continue
        entity_name = str(collection.get("entity") or "")
        try:
            candidates = {op: canonical_write_action_id(entity_name, op) for op in ("create", "update", "delete")}
            candidates.update({op: canonical_read_action_id(str(collection.get("name") or ""), op) for op in ("list", "get")})
        except ValueError:
            continue
        actions = {op: action for op, action in candidates.items() if action in module.action_method_map}
        if not include_without_create and "create" not in actions:
            continue
        names = [str(item.get("name")) for item in collection.get("fields") or [] if isinstance(item, Mapping)]
        entities.append(_Entity(
            module=owner, collection=dict(collection), entity=entity_name,
            id_field=record_id_field(collection, names), owner_field=collection.get("owner_field"),
            tenancy=str(collection.get("tenancy") or ""), actions=actions,
        ))
    return entities


@dataclass(frozen=True)
class _PlanStore:
    store: Any
    plans: list[Any]
    default_plan_id: str | None


def _plan_stores(config: Any) -> list[_PlanStore]:
    if config is None:
        return []
    if config.products:
        return [_PlanStore(product.assignment_store, list(product.plans), product.default_plan_id) for product in config.products]
    return [_PlanStore(config.assignment_store, list(config.plans), config.default_plan_id)]


def _default_capabilities(config: Any) -> frozenset[str]:
    granted: set[str] = set()
    for item in _plan_stores(config):
        for plan in item.plans:
            if plan.plan_id == item.default_plan_id:
                granted.update(plan.capabilities or [])
    return frozenset(granted)


def _granting_plan(config: Any, capabilities: set[str]) -> tuple[_PlanStore, Any] | None:
    """The first declared plan granting every capability, else the one granting the most."""
    best: tuple[int, _PlanStore, Any] | None = None
    for item in _plan_stores(config):
        for plan in item.plans:
            covered = len(capabilities & set(plan.capabilities or []))
            if covered and (best is None or covered > best[0]):
                best = (covered, item, plan)
    return (best[1], best[2]) if best else None


def _assignment_store_defect(run: _SmokeRun, item: _PlanStore, plan: Any) -> tuple[str, str] | None:
    """Why no user can be granted ``plan`` through the declared assignment store, if anything."""
    store = item.store
    if store is None:
        return (
            f"Plan {plan.plan_id!r} grants capabilities but config/subscriptions.yaml declares no assignment_store, "
            "so no user can ever hold it.",
            "config/subscriptions.yaml",
        )
    if not store.user_id_field:
        return (
            f"assignment_store keys subscriptions by {store.app_id_field!r}/{store.tenant_id_field!r} without a "
            "user_id_field, so one assignment entitles every user of the app; per-user plans cannot be granted.",
            "config/subscriptions.yaml",
        )
    if not [status for status in store.active_statuses or [] if status]:
        return (
            "assignment_store.active_statuses is empty, so no assignment can ever grant a capability.",
            "config/subscriptions.yaml",
        )
    try:
        _alias_collection_name(store.data_alias, run.load.data_contract)
    except KeyError as exc:
        return (
            f"config/subscriptions.yaml assignment_store.data_alias {store.data_alias!r} is not declared in "
            f"data/contract.json aliases, so the entitlement adapter cannot read any assignment and every paid "
            f"capability is denied ({exc.args[0] if exc.args else exc}).",
            "data/contract.json",
        )
    return None


def _assignment_collection(contract: dict[str, Any] | None, alias: str) -> Mapping[str, Any] | None:
    """Find the declared collection behind an assignment alias, including alias-only mappings."""
    from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections

    name = _alias_collection_name(alias, contract)
    collections = [
        collection
        for _owner, _kind, collection in iter_data_contract_collections(contract, require_complete_ownership=False)
        if str(collection.get("mongo_collection") or collection.get("name") or "") == name
    ]
    if not collections:
        return None
    return next((collection for collection in collections if collection.get("data_alias") == alias), collections[0])


def _unique_assignment_value(name: str, field: Mapping[str, Any]) -> Any:
    """Use a fresh value for an otherwise absent key in a declared unique index."""
    kind = _kind({}, field)
    if kind in {None, "string"}:
        if _enum({}, field):
            raise ValueError(f"Cannot seed a distinct value for enumerated unique assignment field {name!r}")
        return f"smoke-{name}-{uuid4().hex}"
    if kind in {"integer", "number"}:
        return uuid4().int % (1 << 53)
    if kind == "datetime":
        return datetime.now(UTC).isoformat()
    raise ValueError(f"Cannot seed a distinct value for unique assignment field {name!r} of type {kind!r}")


def _required_assignment_value(name: str, field: Mapping[str, Any], store: Any, plan: Any) -> Any:
    from mozaiksai.core.workflow.generator_support.data_contract_fields import parse_default

    if name == store.capabilities_field:
        return list(plan.capabilities or [])
    if name == store.plan_snapshot_field:
        return {"granted_capabilities": list(plan.capabilities or [])}
    if name == "plan_name" and field.get("type") == "string":
        return plan.label
    if name in {"created_at", "updated_at"} and field.get("type") in {"string", "datetime"}:
        return datetime.now(UTC).isoformat()
    has_default, value = parse_default(field, f"assignment_store field {name!r}")
    if has_default:
        return value
    raise ValueError(f"required assignment_store field {name!r} has no declared default or known fixture value")


async def _seed_assignment(run: _SmokeRun, principal: _Principal, item: _PlanStore, plan: Any) -> bool:
    """Write one active assignment through the declared assignment_store data alias.

    A store that cannot hold the assignment is recorded once per defect as
    ``subscriptions.assignment_store``; the calls that follow still run and
    show what a subscriber of that plan actually gets.
    """
    defect = _assignment_store_defect(run, item, plan)
    if defect is not None:
        message, path = defect
        if not any(outcome.message == message for outcome in run.outcomes):
            run.record("subscriptions.assignment_store", False, message, path=path)
        return False
    store = item.store
    record = {
        store.app_id_field: run.app_id,
        store.user_id_field: principal.user_id,
        store.plan_id_field: plan.plan_id,
        store.status_field: next(status for status in store.active_statuses if status),
    }
    if store.tenant_id_field:
        record[store.tenant_id_field] = None
    if store.workspace_id_field:
        record[store.workspace_id_field] = None
    try:
        collection = _assignment_collection(run.load.data_contract, store.data_alias)
        if collection is not None:
            fields = {
                str(entry.get("name")): entry
                for entry in collection.get("fields") or []
                if isinstance(entry, Mapping) and entry.get("name")
            }
            for index in collection.get("indexes") or []:
                if not isinstance(index, Mapping) or index.get("unique") is not True:
                    continue
                for key in index.get("keys") or []:
                    if not isinstance(key, Mapping):
                        continue
                    name = str(key.get("field") or "")
                    if name and name not in record:
                        if name not in fields:
                            raise ValueError(f"Unique assignment index field {name!r} is not declared")
                        record[name] = _unique_assignment_value(name, fields[name])
            for name, field_spec in fields.items():
                if field_spec.get("required") and name not in record:
                    record[name] = _required_assignment_value(name, field_spec, store, plan)
    except ValueError as exc:
        message = f"Cannot seed assignment_store from data/contract.json: {exc}."
        if not any(outcome.message == message for outcome in run.outcomes):
            run.record("subscriptions.assignment_store", False, message, path="data/contract.json")
        return False
    await run.database[_alias_collection_name(store.data_alias, run.load.data_contract)].insert_one(record)
    return True


# --------------------------------------------------------------------------- two-user CRUD


def _owner_value(entity: _Entity, principal: _Principal) -> str | None:
    return principal.workspace_id if entity.tenancy == "per_workspace" else principal.user_id


def _declared_member(schema: Mapping[str, Any], *, kind: str, canonical: str) -> str | None:
    """The response member an output schema declares: the canonical name, else its only member of that kind."""
    if _schema_type(schema) != "object":
        return None
    candidates = [name for name, prop in _properties(schema).items() if _schema_type(prop) == kind]
    return canonical if canonical in candidates else candidates[0] if len(candidates) == 1 else None


def _response_member(body: Any, schema: Mapping[str, Any], *, kind: str, canonical: str) -> Any:
    """Read the declared response member; ambiguous custom envelopes fail closed."""
    name = _declared_member(schema, kind=kind, canonical=canonical)
    return body.get(name) if name is not None and isinstance(body, Mapping) else None


def _items(body: Any, output_schema: Mapping[str, Any]) -> list[Any] | None:
    items = _response_member(body, output_schema, kind="array", canonical="items")
    return list(items) if isinstance(items, list) else None


def _record_id(entity: _Entity, body: Any, output_schema: Mapping[str, Any]) -> Any:
    if not isinstance(body, Mapping) or _schema_type(output_schema) != "object":
        return None
    if entity.id_field in _properties(output_schema):
        return body.get(entity.id_field)
    item = _response_member(body, output_schema, kind="object", canonical="item")
    return item.get(entity.id_field) if isinstance(item, Mapping) else None


def _get_record(entity: _Entity, body: Any, output_schema: Mapping[str, Any]) -> tuple[bool, Any]:
    """Read a get response's record through the get action's declared output schema.

    Returns ``(declared, record)``. As for create, the response is the record
    when the entity's id field is a declared property (a response without that
    id holds no record); otherwise the record is the declared object member,
    ``item`` or the only object property. ``declared`` is False when the
    schema declares neither, so no response can be read as a record or as its
    absence.
    """
    if _schema_type(output_schema) == "object" and entity.id_field in _properties(output_schema):
        return True, body if isinstance(body, Mapping) and body.get(entity.id_field) is not None else None
    name = _declared_member(output_schema, kind="object", canonical="item")
    if name is None:
        return False, None
    return True, body.get(name) if isinstance(body, Mapping) else None


def _lookup_value(entity: _Entity, stored: Mapping[str, Any] | None, *, fixture: Any = None) -> Any:
    """Use the stored canonical get key; it need not be the generated write id."""
    value = stored.get(entity.lookup_field) if stored is not None else None
    if value is None:
        return None
    return value if fixture is not None and entity.lookup_field != "_id" else str(value)


async def _prepare_get_inputs(
    run: _SmokeRun, module: Any, entity: _Entity, principal: _Principal,
    stored: Mapping[str, Any] | None, lookup_value: Any,
) -> tuple[_Principal, dict[str, Any]] | None:
    from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import (
        fixture_record_identity,
    )

    action = entity.actions["get"]
    fixture = getattr(run, "fixtures", {}).get((module.name, action))
    input_field, record_field = fixture_record_identity(fixture, collection=entity.collection, operation="get")
    params = {input_field: lookup_value}
    # The observer owns the lookup for the real row and the missing-row probe.
    record = {**(stored or {}), record_field: lookup_value}
    return await _prepare_action_inputs(run, module, action, principal, params, record=record, identity=params)


def _read_request_method(module: Any, action: str, params: Mapping[str, Any]) -> str:
    """Use existing JSON POST for values the canonical GET route cannot decode."""
    # GET admits strings and bounded declared integers. bool is deliberately
    # excluded from int; JSON POST retains boolean/number/null values exactly.
    properties = _properties(_input_schema(module, action))
    query_scalars = all(
        type(value) is str or (type(value) is int and len(str(value)) <= 16
                               and properties.get(key, {}).get("type") == "integer")
        for key, value in params.items()
    )
    return "GET" if query_scalars else "POST"


async def _call_get(
    run: _SmokeRun, module: Any, entity: _Entity, principal: _Principal,
    stored: Mapping[str, Any] | None, lookup_value: Any,
) -> tuple[int, Any, str] | None:
    prepared = await _prepare_get_inputs(run, module, entity, principal, stored, lookup_value)
    if prepared is None:
        return None
    actor, params = prepared
    return await run.call(_read_request_method(module, entity.actions["get"], params), module.name, entity.actions["get"], actor, params)


def _canonical_get_key_note(entity: _Entity, action: str, lookup_value: Any) -> str:
    """Name the field a canonical get must find a record by, and why (live runs 21-22, 2026-12-04).

    An authored get that looked records up by the generated ``<entity>_id`` missed A's record while
    the probe sent its ``_id``; the message only suggested a fixture, which cannot change the key.
    """
    lookup = entity.lookup_field
    name = entity.collection.get("name")
    if entity.collection.get("search_by"):
        reason = f"{name} declares search_by: {lookup}"
    elif lookup == "_id":
        reason = (f"{name} declares no search_by, and no canonical create assigns its records a "
                  "generated id, so Mongo '_id' is the key every record carries")
    else:
        reason = f"{name} declares no search_by, so the get uses the record id its canonical create assigns"
    return (f" The probe sent A's record {lookup!r} ({lookup_value!r}) as id: {action} finds a record by"
            f" {lookup!r} because {reason}. If the implementation looks records up by another field,"
            f" look them up by {lookup!r}"
            + (", accepting the string and its ObjectId form." if lookup == "_id" else "."))


def _read_scope(principal: _Principal) -> tuple[Any, ...]:
    """What the runtime authorizes a call by: the actor, its workspace, held roles and extra token scopes."""
    return principal.user_id, principal.workspace_id, frozenset(principal.roles), frozenset(principal.extra_scopes)


def _owner_get_miss(
    run: _SmokeRun, module: Any, action: str, status: int | None, *,
    listed_by: _Principal | None, read_by: _Principal | None,
) -> bool:
    """Whether A's canonical get of its own record missed where no fixture or setup could change the request.

    A get fixture must bind its key to the tested row (fixture_record_identity)
    and may supply only declared inputs, so a get declaring no input besides
    'id' can differ only in actor and setup. This probe's own evidence must rule
    both out, or the fixture rule stands:

    - the get returned 404, so the runtime admitted its actor (a refused actor
      gets 403, a rejected input 400), and no get fixture was declared;
    - ``listed_by`` is set only when the stored record carries A as its owner and
      A's own list, called without a list fixture (so no setup, inputs or roles
      of its own), returned that record;
    - the list ran as the same user and workspace, with the same roles and token
      scopes, as the get (``read_by``), so A can read the record under the scope
      the get ran with. A fixture's actor keeps A's user ID with other roles, so
      a matching user ID alone proves nothing.

    The get's lookup then did not find a record its owner can read (live run 53,
    mozaiks#1198: an authored lookup by the string '_id' without its ObjectId
    form, routed to a fixture the contract task was then refused for).
    """
    return (status == 404 and listed_by is not None and read_by is not None
            and _read_scope(listed_by) == _read_scope(read_by)
            and (module.name, action) not in getattr(run, "fixtures", {})
            and set(_properties(_input_schema(module, action))) <= {"id"})


async def _missing_get_lookup(run: _SmokeRun, module: Any, entity: _Entity) -> Any:
    """Find a bounded schema-valid absent key, without changing app data."""
    from jsonschema import Draft7Validator

    from mozaiksai.core.runtime.persistence import MongoPersistenceContext
    from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import (
        fixture_record_identity,
    )

    action = entity.actions["get"]
    fixture = getattr(run, "fixtures", {}).get((module.name, action))
    if fixture is None:
        return f"smoke-missing-{uuid4().hex[:8]}"
    input_field, record_field = fixture_record_identity(fixture, collection=entity.collection, operation="get")
    schema = _properties(_input_schema(module, action))[input_field]
    if schema.get("enum"):
        candidates = schema["enum"][:32]
    else:
        candidates = {
            "string": [f"smoke-missing-{uuid4().hex}"],
            "integer": list(range(32)), "number": list(range(32)), "boolean": [False, True],
        }.get(_schema_type(schema) or "", [])
    names = MongoPersistenceContext(app_id=run.app_id, database_name=run.database_name,
                                    client=run.client, data_contract=run.load.data_contract)
    collection = run.database[names.collection_name(entity.module, str(entity.collection["name"]))]
    validator = Draft7Validator(schema)
    for candidate in candidates:
        if not validator.is_valid(candidate):
            continue
        if await collection.find_one({record_field: candidate}, {"_id": 1}) is None:
            return candidate
    raise ValueError(
        f"{module.name}.{action} missing-record proof is incomplete: no schema-valid absent "
        f"lookup value found within the bounded probe for {input_field!r}"
    )


async def _stored(run: _SmokeRun, entity: _Entity, record_id: Any) -> dict[str, Any] | None:
    from mozaiksai.core.runtime.persistence import MongoPersistenceContext

    names = MongoPersistenceContext(
        app_id=run.app_id, database_name=run.database_name, client=run.client, data_contract=run.load.data_contract,
    )
    try:
        collection_name = names.collection_name(entity.module, str(entity.collection.get("name")))
    except Exception:
        return None
    values: list[Any] = [record_id]
    if entity.id_field == "_id":
        from bson import ObjectId

        if ObjectId.is_valid(str(record_id)):
            values.append(ObjectId(str(record_id)))
    document = await run.database[collection_name].find_one({entity.id_field: {"$in": values}})
    return dict(document) if document else None


async def _stored_fields(run: _SmokeRun, entity: _Entity) -> list[str]:
    from mozaiksai.core.runtime.persistence import MongoPersistenceContext

    names = MongoPersistenceContext(
        app_id=run.app_id, database_name=run.database_name, client=run.client, data_contract=run.load.data_contract,
    )
    try:
        collection_name = names.collection_name(entity.module, str(entity.collection.get("name")))
    except Exception:
        return []
    document = await run.database[collection_name].find_one({})
    return sorted(str(key) for key in (document or {}) if key != "_id")


async def _crud(run: _SmokeRun, entity: _Entity) -> None:
    module = next(item for item in run.load.modules if item.name == entity.module)
    actions = dict(entity.actions)
    tag = f"crud.{entity.label}"
    path_repo = f"modules/{entity.module}/backend/repo.py"
    for operation, action in list(actions.items()):
        surface = module.action_api_surface_map.get(action)
        if surface in _UNREACHABLE_SURFACES:
            run.not_run(f"{tag}.{operation}", f"{action} is on the {surface} surface; signed-in users cannot call it over HTTP.")
            del actions[operation]
    stock_posts = entity.module == "user_posts" and (
        (run.app_root / _STOCK_USER_POSTS_PROOF).is_file() if run.external_probe else _has_stock_user_posts(run.app_root)
    )
    if stock_posts and run.load.auth_contract is not None:
        grants = set(run.scopes).union(*run.role_grants().values())
        withheld = {op for op, action in actions.items() if set(module.action_permissions_map[action]) - grants}
        # Positive checks need a created record. Never skip a granted read or write
        # just because its prerequisite creation is unavailable.
        if "create" not in withheld or withheld == actions.keys():
            for op in sorted(withheld):
                action = actions.pop(op)
                method = "GET" if module.action_api_surface_map[action] == "public_readonly" else "POST"
                params = _required_params(_input_schema(module, action), _fields(entity))
                await run._deny_roleless(method, entity.module, action, run.principal("A"), params)
    if "create" not in actions:
        return
    owned = entity.tenancy in {"per_user", "per_workspace"}
    a, b = run.principal("A"), run.principal("B")
    # A and B hold the same plan, so any refusal of B is ownership, never entitlement.
    # Without config/subscriptions.yaml the host wires no entitlement adapter and
    # every gate allows, exactly as in production.
    gates = {module.action_entitlement_map.get(action) for action in actions.values()} - {None, ""}
    if gates and run.load.subscriptions_config is not None:
        choice = _granting_plan(run.load.subscriptions_config, set(gates))
        if choice is None:
            run.record(f"{tag}.plan", False, f"{entity.label} actions gate on {sorted(gates)} but no plan grants them.",
                       path="config/subscriptions.yaml")
        elif await _seed_assignment(run, a, choice[0], choice[1]) and owned:
            await _seed_assignment(run, b, choice[0], choice[1])

    def failure_path() -> str:
        return run.last_exception_path or f"modules/{entity.module}/backend/service.py"

    def describe(action: str, who: str, sent: Any = None) -> str:
        return f"{entity.module}.{action} as user {who}" + (f" with {sent}" if sent is not None else "")

    fields = _fields(entity)
    create = actions["create"]
    payload = _required_params(_input_schema(module, create), fields)
    prepared = await _prepare_action_inputs(run, module, create, a, payload)
    if prepared is None:
        return
    create_actor, payload = prepared
    status, body, summary = await run.call("POST", entity.module, create, create_actor, payload)
    record_id = _record_id(entity, body, _output_schema(module, create)) if 200 <= status < 300 else None
    stored = await _stored(run, entity, record_id) if record_id is not None else None
    no_record = f"user A's {create} produced no stored record to act on"
    if not 200 <= status < 300:
        run.record_positive_failure(f"{tag}.a_create",
                   f"{describe(create, 'A', payload)}: expected 2xx with the created record, got {summary}.",
                   module=entity.module, action=create, status=status, path=failure_path())
    elif record_id is None:
        keys = sorted(body) if isinstance(body, Mapping) else type(body).__name__
        run.record(f"{tag}.a_create", False,
                   f"{describe(create, 'A')} returned {status} without the record id {entity.id_field!r} the data "
                   f"contract declares (response keys: {keys}).",
                   path=path_repo)
    elif stored is None:
        no_record = f"user A's {create} returned {entity.id_field}={record_id!r}, which no stored record has"
        run.record(f"{tag}.a_create", False,
                   f"{describe(create, 'A')} returned {entity.id_field}={record_id!r} but no stored {entity.label} "
                   f"record has that {entity.id_field}; the stored record fields are {await _stored_fields(run, entity)} "
                   f"where the data contract declares id field {entity.id_field!r} and owner field "
                   f"{entity.owner_field!r}. Reads, updates and deletes by the returned id can never find it.",
                   path=path_repo)
    elif owned and entity.owner_field and stored.get(entity.owner_field) != _owner_value(entity, a):
        run.record(f"{tag}.a_create", False,
                   f"The {entity.label} record user A created stores owner field {entity.owner_field!r} = "
                   f"{stored.get(entity.owner_field)!r}, expected {_owner_value(entity, a)!r} "
                   f"(stored fields: {sorted(key for key in stored if key != '_id')}).",
                   path=path_repo)
    else:
        run.record(f"{tag}.a_create", True, f"A created {entity.entity} {entity.id_field}={record_id!r}.")
    has_record = stored is not None
    # Evidence for _owner_get_miss: the stored record carries A as its owner. A
    # failed owner check leaves has_record true for the checks below, but never
    # counts as proof that the record is A's to read.
    owner = _owner_value(entity, a)
    owner_stored = bool(stored is not None and owned and entity.owner_field and owner is not None
                        and stored.get(entity.owner_field) == owner)
    get_fixture = getattr(run, "fixtures", {}).get((module.name, actions.get("get")))
    lookup_value = _lookup_value(entity, stored, fixture=get_fixture)
    no_lookup = f"the stored record has no value for canonical get lookup {entity.lookup_field!r}"

    def listed_ids(body: Any) -> list[Any] | None:
        items = _items(body, _output_schema(module, actions["list"]))
        return None if items is None else [item.get(entity.id_field) for item in items if isinstance(item, Mapping)]

    # The principal whose own list returned A's owned record, when that list had
    # no fixture: no setup, inputs or roles of its own (see _owner_get_miss).
    listed_by: _Principal | None = None
    if "list" in actions and (prepared := await _prepare_action_inputs(run, module, actions["list"], a, {})) is not None:
        status, body, summary = await run.call(
            _read_request_method(module, actions["list"], prepared[1]), entity.module, actions["list"], prepared[0], prepared[1],
        )
        list_actor = run.last_principal
        listed = listed_ids(body)
        if not 200 <= status < 300 or listed is None:
            run.record_positive_failure(f"{tag}.a_list",
                       f"{describe(actions['list'], 'A')}: expected 2xx with the declared record array, got {summary}.",
                       module=entity.module, action=actions["list"], status=status, path=failure_path())
        elif has_record and record_id not in listed:
            run.record(f"{tag}.a_list", False,
                       f"{describe(actions['list'], 'A')} did not list A's own record {record_id!r} "
                       f"(listed {entity.id_field} values: {listed[:5]}).", path=path_repo)
        else:
            if (owner_stored and record_id in listed
                    and (module.name, actions["list"]) not in getattr(run, "fixtures", {})):
                listed_by = list_actor
            run.record(f"{tag}.a_list", True,
                       f"A lists {len(listed)} record(s)" + (", including its own." if has_record else "."))
    get_schema = _output_schema(module, actions["get"]) if "get" in actions else {}
    path_manifest = f"modules/{entity.module}/module.yaml"
    undeclared_get = (
        f"{entity.module}.{actions.get('get')} declares no response record: its output schema names neither the "
        f"id field {entity.id_field!r} nor one object member such as 'item'"
    )
    if "get" in actions:
        try:
            missing_id = await _missing_get_lookup(run, module, entity)
        except ValueError as error:
            run.record(f"{tag}.get_missing", False, str(error), path=path_manifest)
            response = None
        else:
            response = await _call_get(run, module, entity, a, stored, missing_id)
        if response is not None:
            status, body, summary = response
            declared, record = _get_record(entity, body, get_schema)
            if 200 <= status < 300 and not declared:
                run.record(f"{tag}.get_missing", False,
                           f"{describe(actions['get'], 'A')} for an id that does not exist returned {status}, but "
                           f"{undeclared_get}, so the response cannot be read as not found.", path=path_manifest)
            else:
                found_nothing = status == 404 or (200 <= status < 300 and not record)
                run.record(f"{tag}.get_missing", found_nothing,
                           f"{describe(actions['get'], 'A')} for an id that does not exist: "
                           + ("not found." if found_nothing else f"expected 404, got {summary}."),
                           path=None if found_nothing else failure_path())
        if not has_record:
            run.not_run(f"{tag}.a_get", no_record)
        elif lookup_value is None:
            run.record(f"{tag}.a_get", False, no_lookup, path=path_repo)
        elif (response := await _call_get(run, module, entity, a, stored, lookup_value)) is not None:
            status, body, summary = response
            declared, record = _get_record(entity, body, get_schema)
            if 200 <= status < 300 and not declared:
                run.record(f"{tag}.a_get", False,
                           f"{describe(actions['get'], 'A')}(id={lookup_value!r}) returned {status}, but "
                           f"{undeclared_get}, so A's record cannot be read from it.", path=path_manifest)
            elif not 200 <= status < 300 or not isinstance(record, Mapping) or record.get(entity.id_field) != record_id:
                note = _canonical_get_key_note(entity, actions['get'], lookup_value)
                lookup_miss = _owner_get_miss(run, module, actions["get"], status,
                                              listed_by=listed_by, read_by=run.last_principal)
                if lookup_miss:
                    note += (f" {actions['get']} declares no input besides 'id', the runtime admitted A, and A's own"
                             f" {actions['list']}, sent as the same user with the same roles and scopes, had just"
                             " returned this record, which stores A as its owner. So A can read it and no fixture"
                             " or setup can change this request: the get's lookup did not find it.")
                run.record_positive_failure(f"{tag}.a_get",
                           f"{describe(actions['get'], 'A')}(id={lookup_value!r}): expected 2xx with A's record, got {summary}."
                           + note,
                           module=entity.module, action=actions["get"], status=status, path=failure_path(),
                           fixture_can_change=not lookup_miss)
            else:
                run.record(f"{tag}.a_get", True, "A reads its own record by id.")
    if owned and "list" in actions:
        if not has_record:
            run.not_run(f"{tag}.b_list_isolated", no_record)
        elif (prepared := await _prepare_action_inputs(run, module, actions["list"], b, {})) is not None:
            status, body, summary = await run.call(
                _read_request_method(module, actions["list"], prepared[1]), entity.module, actions["list"], prepared[0], prepared[1],
            )
            listed = listed_ids(body)
            if not 200 <= status < 300 or listed is None:
                run.record_positive_failure(f"{tag}.b_list_isolated",
                           f"{describe(actions['list'], 'B')}: expected 2xx with B's declared record array, got {summary}.",
                           module=entity.module, action=actions["list"], status=status, path=failure_path())
            elif record_id in listed:
                run.record(f"{tag}.b_list_isolated", False,
                           f"{describe(actions['list'], 'B')} returned user A's record {record_id!r}; "
                           f"{entity.tenancy} records must be visible only to their owner.", path=path_repo)
            else:
                run.record(f"{tag}.b_list_isolated", True, "B's list does not include A's record.")
    if owned and "get" in actions:
        if not has_record:
            run.not_run(f"{tag}.b_get_isolated", no_record)
        elif lookup_value is None:
            run.not_run(f"{tag}.b_get_isolated", no_lookup)
        elif (response := await _call_get(run, module, entity, b, stored, lookup_value)) is not None:
            status, body, summary = response
            declared, record = _get_record(entity, body, get_schema)
            if 200 <= status < 300 and not declared:
                run.record(f"{tag}.b_get_isolated", False,
                           f"{describe(actions['get'], 'B')}(id={lookup_value!r}) returned {status}, but "
                           f"{undeclared_get}, so B's isolation from A's record cannot be checked.",
                           path=path_manifest)
            elif 200 <= status < 300 and isinstance(record, Mapping) and record:
                run.record(f"{tag}.b_get_isolated", False,
                           f"{describe(actions['get'], 'B')}(id={lookup_value!r}) returned user A's record.", path=path_repo)
            elif status >= 500 or status == 0:
                run.record(f"{tag}.b_get_isolated", False,
                           f"{describe(actions['get'], 'B')}(id={lookup_value!r}): expected 404, got {summary}.",
                           path=failure_path())
            else:
                run.record(f"{tag}.b_get_isolated", True, f"B cannot read A's record ({status}).")

    update_schema = _input_schema(module, actions["update"]) if "update" in actions else {}
    update_field = _update_field(update_schema, entity) if "update" in actions else None
    update_props = _properties(update_schema)

    def update_params(current: Mapping[str, Any], who: str) -> dict[str, Any]:
        params: dict[str, Any] = {entity.id_field: record_id}
        if update_field:
            params[update_field] = _changed_value(
                current.get(update_field), update_props.get(update_field, {}), fields.get(update_field), f"user {who}",
            )
        return params

    for operation in ("update", "delete"):
        if not owned or operation not in actions:
            continue
        check = f"{tag}.b_{operation}_denied"
        if not has_record:
            run.not_run(check, no_record)
            continue
        action = actions[operation]
        before = await _stored(run, entity, record_id) or {}
        params = update_params(before, "B") if operation == "update" else {entity.id_field: record_id}
        prepared = await _prepare_action_inputs(run, module, action, b, params, record=before,
                                               identity={entity.id_field: record_id})
        if prepared is None:
            continue
        actor, params = prepared
        prepared_before = await _stored(run, entity, record_id)
        if prepared_before is None:
            run.record(f"fixture.{entity.module}.{action}", False,
                       "Setup removed the observer's target record before the independent action check.",
                       path=f"modules/{entity.module}/contracts/fixtures.yaml")
            continue
        before = prepared_before
        status, _body, summary = await run.call("POST", entity.module, action, actor, params)
        after = await _stored(run, entity, record_id)
        if status == 402:
            run.record(check, False,
                       f"{describe(action, 'B')} on user A's record was refused by the entitlement gate ({summary}), "
                       "although B holds the same plan as A; ownership was never exercised.", path=failure_path())
        elif status >= 500 or status == 0:
            run.record(check, False, f"{describe(action, 'B')} on user A's record: expected 403/404, got {summary}.",
                       path=failure_path())
        elif after is None if operation == "delete" else after != before:
            verb = "deleted" if operation == "delete" else "changed"
            run.record(check, False,
                       f"{describe(action, 'B')} {verb} user A's record {record_id!r} ({status}); "
                       f"{entity.tenancy} records must be writable only by their owner.",
                       path=path_repo)
        else:
            run.record(check, True, f"B's {operation} of A's record is refused ({status}); the record is unchanged.")

    if "update" in actions:
        if not has_record:
            run.not_run(f"{tag}.a_update", no_record)
        else:
            before = await _stored(run, entity, record_id) or {}
            params = update_params(before, "A")
            prepared = await _prepare_action_inputs(run, module, actions["update"], a, params, record=before,
                                                   identity={entity.id_field: record_id})
            if prepared is None:
                return
            actor, params = prepared
            prepared_before = await _stored(run, entity, record_id)
            if prepared_before is None:
                run.record(f"fixture.{entity.module}.{actions['update']}", False,
                           "Setup removed the observer's target record before the independent action check.",
                           path=f"modules/{entity.module}/contracts/fixtures.yaml")
                return
            before = prepared_before
            changed_fields = [name for name, value in params.items()
                              if name in fields and name not in {entity.id_field, entity.owner_field}
                              and not _stored_field_matches_input(before.get(name), value, fields[name], update_props.get(name, {}))]
            if (getattr(run, "fixtures", {}).get((entity.module, actions["update"])) is not None
                    and update_field is not None and not changed_fields):
                run.record(f"fixture.{entity.module}.{actions['update']}", False,
                           "Update fixture must change an observable declared record field.",
                           path=f"modules/{entity.module}/contracts/fixtures.yaml")
                return
            status, _body, summary = await run.call("POST", entity.module, actions["update"], actor, params)
            after = await _stored(run, entity, record_id) or {}
            if not 200 <= status < 300:
                run.record_positive_failure(f"{tag}.a_update",
                           f"{describe(actions['update'], 'A', params)} on its own record: expected 2xx, got {summary}.",
                           module=entity.module, action=actions["update"], status=status, path=failure_path())
            elif changed_fields and any(
                not _stored_field_matches_input(after.get(name), params[name], fields[name], update_props.get(name, {}))
                for name in changed_fields
            ):
                run.record(f"{tag}.a_update", False,
                           f"{describe(actions['update'], 'A', params)} returned {status} but the stored "
                           f"fields {changed_fields!r} do not match the requested changes.", path=path_repo)
            else:
                changed = f" ({update_field})" if update_field else ""
                run.record(f"{tag}.a_update", True, f"A updated its own record{changed}.")
    if "delete" in actions:
        if not has_record:
            run.not_run(f"{tag}.a_delete", no_record)
        else:
            before = await _stored(run, entity, record_id) or {}
            prepared = await _prepare_action_inputs(run, module, actions["delete"], a,
                                                   {entity.id_field: record_id}, record=before,
                                                   identity={entity.id_field: record_id})
            if prepared is None:
                return
            actor, params = prepared
            if await _stored(run, entity, record_id) is None:
                run.record(f"fixture.{entity.module}.{actions['delete']}", False,
                           "Setup removed the observer's target record before the independent action check.",
                           path=f"modules/{entity.module}/contracts/fixtures.yaml")
                return
            status, _body, summary = await run.call(
                "POST", entity.module, actions["delete"], actor, params,
            )
            if not 200 <= status < 300:
                run.record_positive_failure(f"{tag}.a_delete",
                           f"{describe(actions['delete'], 'A')} on its own record: expected 2xx, got {summary}.",
                           module=entity.module, action=actions["delete"], status=status, path=failure_path())
            elif stock_posts and actions["delete"] == "delete_post":
                after = await _stored(run, entity, record_id)
                run.record(f"{tag}.a_delete", bool(after and before.get("status") != "deleted" and after.get("status") == "deleted"),
                           "Stock post deletion must change the stored record's status to deleted.", path=path_repo)
            elif await _stored(run, entity, record_id) is not None:
                run.record(f"{tag}.a_delete", False,
                           f"{describe(actions['delete'], 'A')} returned {status} but record {record_id!r} is still stored.",
                           path=path_repo)
            else:
                run.record(f"{tag}.a_delete", True, "A deleted its own record.")


# --------------------------------------------------------------------------- selected-record actions


def _stored_version(row: Mapping[str, Any]) -> datetime | None:
    """Mongo returns managed timestamps as UTC datetimes, including on date fields."""
    stamp = row.get("updated_at")
    if not isinstance(stamp, datetime):
        return None
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)


async def _versioned_action(
    run: _SmokeRun, module: Any, action: str, entity: _Entity, principal: _Principal,
) -> bool:
    """Exercise a custom mutation on its own fresh row, never a guessed id or wall-clock version."""
    from mozaiksai.core.runtime.persistence.collection_writes import (
        EXPECTED_UPDATED_AT,
        MANAGED_TIMESTAMP_FIELDS,
        SCOPE_FIELDS,
        RecordVersion,
    )

    tag = f"mutation.{module.name}.{action}"
    schema = _input_schema(module, action)
    fields = _fields(entity)
    key = entity.id_field
    business_fields = fields.keys() - MANAGED_TIMESTAMP_FIELDS - SCOPE_FIELDS - {key, entity.owner_field, "_id"}
    fixture_path = f"modules/{module.name}/contracts/fixtures.yaml"
    service_path = f"modules/{module.name}/backend/service.py"
    field_name = None
    if (module.name, action) in run.fixtures:
        prepared = await _prepare_action_inputs(run, module, action, principal, {})
        if prepared is None:
            return False
        actor, params = prepared
    else:
        create = entity.actions.get("create")
        if not create or module.action_api_surface_map.get(create) in _UNREACHABLE_SURFACES:
            return run.record(tag, False, f"Add setup in {fixture_path} returning {key} and updated_at.", path=fixture_path)
        create_gate = module.action_entitlement_map.get(create)
        if create_gate and run.load.subscriptions_config and not module.action_entitlement_map.get(action):
            choice = _granting_plan(run.load.subscriptions_config, {create_gate})
            if not choice or not await _seed_assignment(run, principal, *choice):
                return run.record(tag, False, f"No usable plan for {create}.", path="config/subscriptions.yaml")
        # Keep synthetic text distinct from the CRUD row and other probes on unique indexes.
        defaults = _required_params(_input_schema(module, create), fields, label=f" for {action}")
        prepared = await _prepare_action_inputs(run, module, create, principal, defaults)
        if prepared is None:
            return False
        status, body, summary = await run.call("POST", module.name, create, *prepared)
        if not 200 <= status < 300:
            run.record_positive_failure(
                tag, f"{create} could not set up {tag}: {summary}.", module=module.name, action=create,
                status=status, path=run.last_exception_path or service_path,
            )
            return False
        _, row = _get_record(entity, body, _output_schema(module, create))
        if not isinstance(row, Mapping) or key not in row or "updated_at" not in row:
            return run.record(tag, False, f"{create} must return {key} and updated_at on the same record for {tag}.",
                              path=service_path)
        actor = principal
        params = _required_params(schema, fields)
        params.update({key: row[key], EXPECTED_UPDATED_AT: row["updated_at"]})
        if "updated_at" in params:
            params["updated_at"] = row["updated_at"]
        # An edit may require *one of* several optional fields. Only change a declared business field.
        writable = {k: v for k, v in _properties(schema).items() if k in business_fields}
        field_name = _update_field({"properties": writable}, entity)
        if field_name:
            params[field_name] = _changed_value(row.get(field_name), writable[field_name], fields[field_name], action)
    try:
        _validate_fixture_input(module, action, params)
        version = RecordVersion.from_request(module.name, [entity.collection], schema["required"], params)
    except (ValueError, OverflowError) as exc:
        return run.record(tag, False, f"Supply valid inputs for {tag} in {fixture_path}: {exc}", path=fixture_path)
    before = await _stored(run, entity, version.identity)
    if not before or _stored_version(before) != version.stamp:
        return run.record(tag, False, f"{tag} requires the current version of its stored record.", path=fixture_path)
    status, body, summary = await run.call("POST", module.name, action, actor, params)
    if not 200 <= status < 300:
        run.record_positive_failure(
            tag, f"{tag} on a saved record expected 2xx, got {summary}.", module=module.name, action=action,
            status=status, path=run.last_exception_path or service_path,
        )
        return False
    after = await _stored(run, entity, version.identity)
    output = _output_schema(module, action)
    member = _declared_member(output, kind="object", canonical="item")
    props = _properties(output)
    # A response can declare both a summary and an item. Check each independently.
    # A direct row's arbitrary nested objects are business data, not additional rows.
    receipts = [(props, body)] if key in props or "updated_at" in props else []
    if member and (not receipts or member == "item"):
        nested = _properties(props[member])
        if key in nested or "updated_at" in nested:
            receipts.append((nested, body.get(member) if isinstance(body, Mapping) else None))
    for visible, returned in receipts:
        if key in visible and (not isinstance(returned, Mapping) or returned.get(key) != version.identity):
            return run.record(tag, False, f"{tag} did not return the selected record ID.", path=service_path)
    deleted = (_schema_type(props.get("deleted", {})) == "boolean"
               and isinstance(body, Mapping) and body.get("deleted") is True)
    if deleted and after is not None:
        return run.record(tag, False, f"{tag} reported deletion but the selected record remains.", path=service_path)
    if after is None:
        # Only a declared, confirmed deletion can explain the loss of the original row.
        deleted = (deleted and "deleted" in (output.get("required") or ())
                   and all("updated_at" not in columns for columns, _ in receipts))
        if deleted and "_id" in before:
            deleted = await _stored(run, replace(entity, id_field="_id"), before["_id"]) is None
        if deleted:
            return run.record(tag, True, f"{tag} deleted the selected record.")
        return run.record(tag, False, f"{tag} lost the selected record without a verified deletion.", path=service_path)
    stamp = _stored_version(after)
    changed = {name for name in business_fields if before.get(name) != after.get(name)}
    if not changed or stamp is None or stamp <= version.stamp:
        return run.record(tag, False, f"{tag} returned {status} without a stored change and newer version.", path=service_path)
    # A fixture may supply the edit instead of the synthetic probe. An unrelated
    # side effect cannot prove it, but allow services to normalize their inputs.
    inputs = _properties(schema)
    edits = {field_name} if field_name else {
        name for name in business_fields & params.keys() & inputs.keys()
        if not _stored_field_matches_input(before.get(name), params[name], fields[name], inputs[name])
    }
    if edits and edits.isdisjoint(changed):
        return run.record(tag, False, f"{tag} did not persist the edit to {', '.join(sorted(edits))}.", path=service_path)
    for visible, returned in receipts:
        if not isinstance(returned, Mapping):
            return run.record(tag, False, f"{tag} omitted the declared record.", path=service_path)
        if "updated_at" in visible:
            # The returned version must be usable verbatim by the next conditional write.
            value = returned.get("updated_at")
            try:
                receipt = RecordVersion.from_request(
                    module.name, [entity.collection], schema["required"], {key: version.identity, EXPECTED_UPDATED_AT: value},
                )
            except (ValueError, OverflowError):
                return run.record(tag, False, f"{tag} returned an unusable record version.", path=service_path)
            if receipt.stamp != stamp:
                return run.record(tag, False, f"{tag} returned a stale updated_at for the selected row.", path=service_path)
        for name in sorted(changed & visible.keys()):
            if not _stored_field_matches_input(after.get(name), returned.get(name), fields[name], visible[name]):
                return run.record(tag, False, f"{tag} returned a stale {name} for the selected row.", path=service_path)
    return run.record(tag, True, f"{tag} succeeded and changed the selected record.")


async def _exercise_actions(run: _SmokeRun) -> None:
    """The direct and isolated observers must exercise the same declared actions."""
    from mozaiksai.core.runtime.persistence.collection_writes import (
        EXPECTED_UPDATED_AT,
        version_identity,
        versioned_record_target,
    )

    targets = _contract_entities(run, include_without_create=True)
    entities = [entity for entity in targets if "create" in entity.actions]
    for entity in entities:
        await _crud(run, entity)
    versioned: dict[tuple[str, str], _Entity] = {}
    for module in run.load.modules:
        owned = [entity for entity in targets if entity.module == module.name]
        canonical = {name for entity in owned for name in entity.actions.values()}
        for action in sorted(set(module.action_method_map) - canonical):
            required = _input_schema(module, action).get("required") or ()
            if EXPECTED_UPDATED_AT not in required or module.action_api_surface_map.get(action) in _UNREACHABLE_SURFACES:
                continue
            candidates = [e for e in owned if version_identity(e.collection) in required]
            if not candidates:  # An unrelated business parameter is not a runtime precondition.
                continue
            target = versioned_record_target([e.collection for e in candidates], required)
            if not target:
                run.record(f"mutation.{module.name}.{action}", False, "Expected one versioned record target.",
                           path=f"modules/{module.name}/module.yaml")
                continue
            selected = replace(next(e for e in candidates if e.collection["name"] == target[0]), id_field=target[1])
            versioned[module.name, action] = selected
            if not (module.action_entitlement_map.get(action) and run.load.subscriptions_config is not None):
                await _versioned_action(run, module, action, selected, run.principal(f"mutation {module.name}.{action}"))
    await _entitlements(run, entities, versioned)
    await _remaining_role_checks(run, entities, versioned)


# --------------------------------------------------------------------------- entitlements


async def _gated_params(
    run: _SmokeRun, module: Any, action: str, principal: _Principal, entities: list[_Entity],
) -> tuple[str, dict[str, Any], _Principal] | None:
    """HTTP method and params for one gated call, creating the caller's own record when the action needs one."""
    for entity in entities:
        if entity.module != module.name or action not in entity.actions.values():
            continue
        operation = next(op for op, name in entity.actions.items() if name == action)
        fields = _fields(entity)
        if operation == "list":
            prepared = await _prepare_action_inputs(run, module, action, principal, {})
            return (_read_request_method(module, action, prepared[1]), prepared[1], prepared[0]) if prepared is not None else None
        if operation == "create":
            prepared = await _prepare_action_inputs(
                run, module, action, principal, _required_params(_input_schema(module, action), fields),
            )
            return ("POST", prepared[1], prepared[0]) if prepared is not None else None
        create = entity.actions["create"]
        prepared = await _prepare_action_inputs(
            run, module, create, principal, _required_params(_input_schema(module, create), fields),
        )
        if prepared is None:
            return None
        status, body, _summary = await run.call(
            "POST", module.name, create, prepared[0], prepared[1],
        )
        record_id = _record_id(entity, body, _output_schema(module, create)) if 200 <= status < 300 else None
        record_id = record_id if record_id is not None else "smoke-missing-record"
        stored = await _stored(run, entity, record_id)
        if operation == "get":
            fixture = getattr(run, "fixtures", {}).get((module.name, action))
            lookup = _lookup_value(entity, stored, fixture=fixture)
            if lookup is None:
                try:
                    lookup = await _missing_get_lookup(run, module, entity)
                except ValueError as error:
                    run.record(f"fixture.{module.name}.{action}", False, str(error),
                               path=f"modules/{module.name}/contracts/fixtures.yaml")
                    return None
            prepared = await _prepare_get_inputs(run, module, entity, principal, stored, lookup)
            return (_read_request_method(module, action, prepared[1]), prepared[1], prepared[0]) if prepared is not None else None
        params = {entity.id_field: record_id}
        prepared = await _prepare_action_inputs(run, module, action, principal, params, record=stored, identity=params)
        return ("POST", prepared[1], prepared[0]) if prepared is not None else None
    prepared = await _prepare_action_inputs(
        run, module, action, principal, _required_params(_input_schema(module, action), {}),
    )
    return ("POST", prepared[1], prepared[0]) if prepared is not None else None


def _entitlement_error_path(
    run: _SmokeRun, body: Any, item: _PlanStore, plan: Any, module_name: str,
) -> str:
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict) and detail.get("error_code") == "ENTITLEMENT_UNAVAILABLE":
        # The gate failed before dispatch. Point repair at its store or catalog,
        # never at a service that the runtime did not execute.
        defect = _assignment_store_defect(run, item, plan)
        return defect[1] if defect else "config/subscriptions.yaml"
    return run.last_exception_path or f"modules/{module_name}/backend/service.py"


async def _entitlements(
    run: _SmokeRun, entities: list[_Entity], versioned: Mapping[tuple[str, str], _Entity] | None = None,
) -> None:
    config = run.load.subscriptions_config
    if config is None:
        return
    default_caps = _default_capabilities(config)
    seeded: dict[str, _Principal] = {}
    for module in run.load.modules:
        for action, capability in sorted(module.action_entitlement_map.items()):
            if not capability:
                continue
            tag = f"entitlement.{module.name}.{action}"
            surface = module.action_api_surface_map.get(action)
            if surface in _UNREACHABLE_SURFACES:
                run.not_run(tag, f"{action} is on the {surface} surface; signed-in users cannot call it over HTTP.")
                continue
            choice = _granting_plan(config, {capability})
            if choice is None:
                run.record(f"{tag}.granted_by_plan", False,
                           f"{module.name}.{action} gates on {capability!r} but no plan in config/subscriptions.yaml "
                           "grants it, so no subscriber can ever use this action.",
                           path="config/subscriptions.yaml")
                continue
            item, plan = choice
            if capability in default_caps:
                run.not_run(f"{tag}.default_plan_denied",
                            f"{capability!r} is granted by the default plan, so there is no unentitled user to deny.")
            else:
                principal = run.principal("default plan")
                prepared = await _gated_params(run, module, action, principal, entities)
                if prepared is not None:
                    method, params, actor = prepared
                    status, body, summary = await run.call(method, module.name, action, actor, params)
                    detail = body.get("detail") if isinstance(body, dict) else None
                    denied = (status == 402 and isinstance(detail, dict)
                              and detail.get("error_code") == "ENTITLEMENT_REQUIRED"
                              and detail.get("capability_id") == capability)
                    run.record(
                        f"{tag}.default_plan_denied", denied,
                        f"{module.name}.{action} as a default-plan user without {capability!r}: "
                        + ("denied with 402." if denied else f"expected 402 ENTITLEMENT_REQUIRED, got {summary}."),
                        path=None if denied else (
                            f"modules/{module.name}/module.yaml" if 200 <= status < 300 or status == 403
                            else _entitlement_error_path(run, body, item, plan, module.name)
                        ),
                    )
            target = (versioned or {}).get((module.name, action))
            label = f"plan {plan.plan_id}" + (f" {module.name}.{action}" if target else "")
            if label not in seeded:
                # A failed seed is recorded; the call below still runs and shows
                # what a paying user of this plan actually gets.
                seeded[label] = run.principal(label)
                await _seed_assignment(run, seeded[label], item, plan)
            principal = seeded[label]
            if target:
                allowed = await _versioned_action(run, module, action, target, principal)
                if allowed:
                    run.record(f"{tag}.entitled_allowed", True, f"{module.name}.{action} allowed on {plan.plan_id}.")
                continue
            prepared = await _gated_params(run, module, action, principal, entities)
            if prepared is None:
                continue
            method, params, actor = prepared
            status, body, summary = await run.call(method, module.name, action, actor, params)
            allowed = status not in {0, 401, 402, 403} and status < 500
            run.record(
                f"{tag}.entitled_allowed", allowed,
                f"{module.name}.{action} as a user with an active {plan.plan_id!r} assignment granting {capability!r}: "
                + (f"allowed ({status})." if allowed else f"expected the gate to allow it, got {summary}."),
                path=None if allowed else (
                    f"modules/{module.name}/module.yaml" if status == 403
                    else "config/subscriptions.yaml" if status == 402
                    else _entitlement_error_path(run, body, item, plan, module.name)
                ),
            )


async def _remaining_role_checks(
    run: _SmokeRun, entities: list[_Entity], versioned: Mapping[tuple[str, str], _Entity] | None = None,
) -> None:
    """Exercise declared role actions outside CRUD; never claim unobserved success."""
    granted = set().union(*run.role_grants().values()) - set(run.scopes)
    for module in run.load.modules:
        for action, permissions in sorted(module.action_permissions_map.items()):
            if not granted.intersection(permissions or ()):
                continue
            key = (module.name, action)
            if versioned and key in versioned:
                # run.call checked both actors during the positive probe. Never replay a failed mutation.
                continue
            tag = f"role.{module.name}.{action}"
            if module.action_api_surface_map.get(action) in _UNREACHABLE_SURFACES:
                run.not_run(tag, "This role action is not on a user-callable HTTP surface.")
                continue
            status = None
            if key not in run.role_denials_checked or key not in run.role_successes:
                principal = run.principal(f"role check {module.name}.{action}")
                gate = module.action_entitlement_map.get(action)
                if gate and run.load.subscriptions_config is not None:
                    choice = _granting_plan(run.load.subscriptions_config, {gate})
                    if choice:
                        await _seed_assignment(run, principal, choice[0], choice[1])
                prepared = await _gated_params(run, module, action, principal, entities)
                if prepared is not None:
                    method, params, actor = prepared
                    status, _body, _summary = await run.call(method, module.name, action, actor, params)
            if key not in run.role_successes:
                run.record_positive_failure(
                    f"{tag}.holder_allowed",
                    f"No successful role-bearing execution was observed for {module.name}.{action}; "
                    f"last response: {run.role_responses.get(key, 'not run')}. "
                    "A denied non-holder alone does not prove that the authorized action works.",
                    module=module.name, action=action, status=status,
                    path=run.last_exception_path or f"modules/{module.name}/backend/service.py",
                )


# --------------------------------------------------------------------------- entry point


def _summary(outcomes: list[dict[str, Any]], meta: Mapping[str, Any], *, started: float) -> dict[str, Any]:
    failures = [outcome for outcome in outcomes if outcome.get("status") == "failed"]
    not_run = sum(outcome.get("status") == "not_run" for outcome in outcomes)
    passed = not failures
    ran = len(outcomes) - not_run
    message = (
        f"Generated app booted and passed {ran} runtime check(s) as two signed-in users."
        if passed else
        f"{len(failures)} of {ran} runtime check(s) failed when the generated app was booted and used"
        + (f"; {not_run} more could not run." if not_run else ".")
    )
    return {
        "contract_version": SMOKE_CONTRACT_VERSION,
        "status": "passed" if passed else "failed",
        "passed": passed,
        "skipped_reason": None,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "app_id": meta.get("app_id"),
        "principals": meta.get("principals") or {},
        "results": outcomes,
        "events_emitted": meta.get("events_emitted") or [],
        "checks": [{
            "id": "app_runtime_smoke",
            "passed": passed,
            "status": "passed" if passed else "failed",
            "message": message,
            "details": {
                "status": "passed" if passed else "failed",
                "check_count": ran,
                "failed_check_count": len(failures),
                "not_run_check_count": not_run,
            },
        }],
        "failed_tests": [
            {
                "test": "app_runtime_smoke",
                "check": outcome.get("check"),
                **({"path": outcome["path"]} if outcome.get("path") else {}),
                "error": outcome.get("message"),
                "fix_suggestion": _FIX_SUGGESTION,
                **({"input_provenance": outcome["details"]["input_provenance"]}
                   if "input_provenance" in outcome.get("details", {}) else {}),
            }
            for outcome in failures
        ],
        "warnings": [],
    }


__all__ = [
    "SMOKE_TIMEOUT_SECONDS",
    "child_environment",
    "preflight_contained_imported_smoke",
    "resolve_smoke_mongo_uri",
    "run_app_runtime_smoke",
    "run_contained_imported_app_runtime_smoke",
]


# --------------------------------------------------------------------------- child process


async def _child_run(request: Mapping[str, Any], emit: Callable[..., None], initial_environment: set[str]) -> None:
    from motor.motor_asyncio import AsyncIOMotorClient

    client: Any = AsyncIOMotorClient(str(request["mongo_uri"]), serverSelectionTimeoutMS=int(_PING_TIMEOUT_SECONDS * 1000))
    run = _SmokeRun(Path(str(request["app_root"])), client, str(request["database_name"]), emit)
    runtime_logger = logging.getLogger(_RUNTIME_LOGGER)
    runtime_logger.addHandler(run.capture)
    try:
        if await _boot(run, initial_environment):
            await _exercise_actions(run)
    except Exception as exc:  # report the gate's own failure as a check, never a silent pass
        run.record("smoke.error", False, f"The runtime smoke could not complete: {type(exc).__name__}: {exc}")
    finally:
        if run.http is not None:
            await run.http.aclose()
        runtime_logger.removeHandler(run.capture)
        client.close()
    emit(
        "done",
        app_id=run.app_id,
        principals={
            label: {"user_id": principal.user_id, "workspace_id": principal.workspace_id,
                    "scopes": [*run.scopes, *principal.extra_scopes], "roles": list(principal.roles)}
            for label, principal in run.principals.items()
        },
        events_emitted=sorted(set(run.events)),
    )


def _child_main(request: Mapping[str, Any] | None = None) -> int:
    """Entry point of ``python -m`` this module: one smoke run, results as JSON lines on stdout."""
    initial_environment = set(os.environ)
    if request is None:
        request = json.loads(sys.stdin.read() or "{}")
    channel = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    sys.stdout = sys.stderr  # generated code's prints never reach the result channel

    def emit(kind: str, **data: Any) -> None:
        channel.write(_EVENT_PREFIX + json.dumps({"event": kind, **data}, default=str) + "\n")
        channel.flush()

    asyncio.run(_child_run(request, emit, initial_environment))
    channel.close()
    return 0


async def _serve_imported_app(database_name: str, observer_nonce: str, mongo_uri: str) -> int:
    """A serves untrusted app behavior; its stdout is never a result channel."""
    import uvicorn
    from motor.motor_asyncio import AsyncIOMotorClient

    client: Any = AsyncIOMotorClient(mongo_uri, serverSelectionTimeoutMS=2000)
    run = _SmokeRun(Path(_CONTAINED_APP_ROOT), client, database_name, lambda *_args, **_kwargs: None)
    run.external_server = True
    run.probe_nonce = observer_nonce
    run.served_exceptions = _ServedExceptionCapture(run.app_root)
    runtime_logger = logging.getLogger(_RUNTIME_LOGGER)
    runtime_logger.addHandler(run.served_exceptions)
    try:
        booted = await _boot(run, set(os.environ))
        if not booted or any(outcome.passed is False for outcome in run.outcomes):
            return 1
        await run.http.aclose()
        run.http = None
        server = uvicorn.Server(uvicorn.Config(run.app, host="127.0.0.1", port=8000,
                                               access_log=False, log_level="warning"))
        await server.serve()
        return 0
    finally:
        runtime_logger.removeHandler(run.served_exceptions)
        if run.http is not None:
            await run.http.aclose()
        client.close()


def _probe_contracts(run: _SmokeRun) -> None:
    """Load only copied declarative files; B has no imported Python mount."""
    import yaml

    from mozaiksai.core.runtime.app.auth_contract import load_app_auth_contract
    from mozaiksai.core.runtime.app.module_loader import ModuleDefinition
    from mozaiksai.core.runtime.app.subscriptions_loader import load_subscriptions_config
    from mozaiksai.core.runtime.persistence.intent_loader import (
        iter_data_contract_collections,
        load_data_contract,
    )
    from mozaiksai.core.workflow.generator_support.module_write_actions import auth_contract_scopes

    root = run.app_root
    modules_root = root / "modules"
    modules = []
    if modules_root.is_dir():
        for directory in sorted(modules_root.iterdir()):
            manifest = directory / "module.yaml"
            if directory.is_dir() and manifest.is_file():
                modules.append(ModuleDefinition.model_validate(yaml.safe_load(
                    manifest.read_text(encoding="utf-8"))))
    app_config = json.loads((root / "app.json").read_text(encoding="utf-8"))
    contract = load_data_contract(root)
    run.load = SimpleNamespace(
        modules=modules, data_contract=contract,
        subscriptions_config=load_subscriptions_config(root),
        auth_contract=load_app_auth_contract(root, auth_required=app_config.get("authRequired", False)),
        definition=SimpleNamespace(config=app_config),
    )
    run.app_id = _app_id(run.load)
    auth_yaml = root / "config" / "auth.yaml"
    run.scopes = sorted(auth_contract_scopes(
        {"config/auth.yaml": auth_yaml.read_text(encoding="utf-8")} if auth_yaml.is_file() else {},
        include_role_grants=False,
    ))
    run.workspace_claims = any(
        collection.get("tenancy") == "per_workspace"
        for _owner, _kind, collection in iter_data_contract_collections(contract, require_complete_ownership=False)
    )
    _load_fixtures(run)


async def _probe_imported_app(database_name: str, observer_nonce: str,
                              emit: Callable[..., None]) -> None:
    """B checks loopback HTTP and Mongo from a process without imported source."""
    from httpx import AsyncClient, HTTPError
    from motor.motor_asyncio import AsyncIOMotorClient

    mongo_uri = "mongodb://127.0.0.1:27017/?directConnection=true"
    client: Any = AsyncIOMotorClient(mongo_uri, serverSelectionTimeoutMS=2000)
    run = _SmokeRun(Path(_CONTAINED_PLAN_ROOT), client, database_name, emit)
    run.external_probe = True
    run.probe_nonce = observer_nonce
    run.http = AsyncClient(base_url="http://127.0.0.1:8000", timeout=_REQUEST_TIMEOUT_SECONDS,
                           trust_env=False)
    try:
        _probe_contracts(run)
        expected_modules = sorted(module.name for module in run.load.modules)
        deadline = time.monotonic() + _CONTAINER_STARTUP_SECONDS
        response: Any = None
        while time.monotonic() < deadline:
            try:
                response = await run.http.get("/__mozaiks_smoke_ready", timeout=1.0)
                if response.status_code == 200:
                    break
            except (HTTPError, OSError, TimeoutError):
                pass
            await asyncio.sleep(0.2)
        try:
            observed = response.json() if response is not None and response.status_code == 200 else {}
        except ValueError:
            observed = {}
        ready = (isinstance(observed, dict) and bool(expected_modules)
                 and observed.get("app_id") == run.app_id
                 and observed.get("modules") == expected_modules
                 and observed.get("failed_modules") == [])
        run.record("boot.http_ready", ready,
                   f"Loopback app endpoint {'reported the expected app and modules' if ready else 'did not report the expected app and modules'}.")
        if ready:
            await client.admin.command("ping")
            await _exercise_actions(run)
    except Exception as exc:
        run.record("smoke.error", False,
                   f"The external observer could not complete: {type(exc).__name__}: {exc}")
    finally:
        await run.http.aclose()
        client.close()
    emit(
        "done", app_id=run.app_id,
        principals={
            label: {"user_id": principal.user_id, "workspace_id": principal.workspace_id,
                    "scopes": [*run.scopes, *principal.extra_scopes], "roles": list(principal.roles)}
            for label, principal in run.principals.items()
        },
        events_emitted=[],
    )


def _trusted_probe_main(database_name: str, observer_nonce: str) -> int:
    def emit(kind: str, **data: Any) -> None:
        print(_EVENT_PREFIX + json.dumps(
            {"event": kind, "observer_nonce": observer_nonce, **data}, default=str,
        ), flush=True)

    asyncio.run(_probe_imported_app(database_name, observer_nonce, emit))
    return 0


def _contained_main(database_name: str, observer_nonce: str) -> int:
    """Start disposable MongoDB and the imported app server on isolated loopback."""
    from pymongo import MongoClient

    database_dir = Path(tempfile.mkdtemp(prefix="mozaiks-smoke-mongo-", dir="/tmp"))
    mongod = subprocess.Popen(
        ["mongod", "--dbpath", str(database_dir), "--bind_ip", "127.0.0.1", "--port", "27017",
         "--nounixsocket", "--quiet"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    mongo_uri = "mongodb://127.0.0.1:27017/?directConnection=true"
    client: MongoClient[dict[str, Any]] = MongoClient(
        mongo_uri, serverSelectionTimeoutMS=500, connectTimeoutMS=500,
    )
    try:
        deadline = time.monotonic() + _CONTAINER_STARTUP_SECONDS
        while time.monotonic() < deadline and mongod.poll() is None:
            try:
                client.admin.command("ping")
                break
            except Exception:
                time.sleep(0.2)
        else:
            print("Contained smoke MongoDB did not start", file=sys.stderr)
            return 1
        return asyncio.run(_serve_imported_app(database_name, observer_nonce, mongo_uri))
    finally:
        client.close()
        if mongod.poll() is None:
            mongod.terminate()
            try:
                mongod.wait(timeout=5)
            except subprocess.TimeoutExpired:
                mongod.kill()
                mongod.wait(timeout=5)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--contained-serve":
        raise SystemExit(_contained_main(sys.argv[2], sys.argv[3]))
    if len(sys.argv) == 4 and sys.argv[1] == "--trusted-probe":
        raise SystemExit(_trusted_probe_main(sys.argv[2], sys.argv[3]))
    raise SystemExit(_child_main())
