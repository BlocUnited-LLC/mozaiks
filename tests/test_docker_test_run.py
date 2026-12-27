"""Run the guarded entry points without a Docker daemon, live Mongo or providers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import sqlite3
import sys
import sysconfig
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts import _docker_test_run as guard
from scripts.isolated_journey_supervisor import IsolatedJourneySupervisor, JourneyProcessError
from tests import test_generated_app_container_smoke as smoke

_DAEMON = "a" * 36
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="native Linux storage guard")


def _records():
    with closing(sqlite3.connect(guard._STATE / "runs.db")) as db:
        return {key: (state, json.loads(payload)) for key, state, payload in db.execute("SELECT * FROM runs")}


class Engine:
    def __init__(self):
        self.free = 64 * guard._GIB
        self.daemon = _DAEMON
        self.builder = "Name: default\nDriver: docker\nNodes:\nName: default\nEndpoint: default\nStatus: running"
        self.calls = []
        self.images = {}
        self.containers = {}
        self.deleted = []
        self.timeouts = []
        self.size = 123
        self.removal = "ok"

    def command(self, *args, **kwargs):
        self.calls.append(args)
        if args == ("buildx", "inspect", "default"):
            return self.builder
        if args[0] == "info":
            return "\t".join([self.daemon, "/var/lib/docker", "host", "kernel", "overlay2"])
        if args[:2] == ("system", "df"):
            return "Images 77GB"
        if args[0] in {"build", "run"}:
            self.timeouts.append(kwargs["timeout"])
            label, run = args[args.index("--label") + 1].split("=")
            assert label == guard._LABEL
            name = "mozaiks-generated-app-smoke"
            if args[0] == "build":
                assert args[args.index("--tag") + 1] == f"{name}:{run}"
                ident = "sha256:" + run * 2
                self.images[ident] = [ident, {label: run}, [f"{name}:{run}"], self.size]
                assert args[1:3] == ("--builder", "default")
                flag = "--metadata-file"
            else:
                assert args[-1] in self.images
                assert args[args.index("--name") + 1] == f"{name}-{run}"
                ident = run * 2
                self.containers[ident] = [ident, {label: run}, f"/{name}-{run}", args[-1], []]
                flag = "--cidfile"
            Path(args[args.index(flag) + 1]).write_text(
                json.dumps({"containerimage.digest": ident}) if args[0] == "build" else ident
            )
            return ident
        if args[0] == "exec":
            assert args[1] in self.containers
            return "10001"
        kind, operation = args[:2]
        assert kind in {"container", "image"}
        objects = self.containers if kind == "container" else self.images
        if operation == "ls":
            if "--filter" in args:
                return "\n".join(k for k, item in objects.items() if item[3] == args[-1].split("=")[1])
            return "\n".join(objects)
        if operation == "inspect":
            if args[3] == "{{.Id}}":
                return next(k for k, item in self.images.items() if args[-1] in item[2])
            return json.dumps(objects[args[-1]])
        assert operation == "rm" and args[2] == ("--force" if kind == "container" else "--no-prune")
        target = args[3]
        _, evidence = _records()[objects[target][1][guard._LABEL]]
        assert evidence[kind] == target and evidence["outcome"] != "running"
        assert evidence["processes_stopped"]
        if self.removal == "error":
            raise guard.GuardError("daemon unavailable")
        if self.removal == "ok":
            self.deleted.append(target)
            del objects[target]
        return ""


@pytest.fixture
def engine(monkeypatch, tmp_path):
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "BUILDX_BUILDER", "BUILDKIT_HOST",
                 "BUILDX_CONFIG", "DOCKER_BUILDKIT", "MOZAIKS_TEST_RESERVE_GIB",
                 "MOZAIKS_TEST_PEAK_GIB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MOZAIKS_RUN_GENERATED_APP_DOCKER_SMOKE", "1")
    monkeypatch.setattr(guard, "_STATE", tmp_path / "private")
    fake = Engine()
    monkeypatch.setattr(guard._Docker, "command", lambda _, *a, **k: fake.command(*a, **k))
    monkeypatch.setattr(guard, "_native_store", lambda *args: tmp_path)
    monkeypatch.setattr(guard, "_free", lambda *_: {"docker": fake.free, "workspace": 32 * guard._GIB})
    return fake


def _run(tmp_path):
    return guard.docker_test_run(workspace=tmp_path, peak_gib=6)


def _allocate(run, tmp_path):
    source = tmp_path / "bundle"
    source.mkdir(exist_ok=True)
    (source / "Dockerfile").write_text("FROM scratch\n")
    return run.build(source), run.start([])


@pytest.mark.parametrize("archive", [True, False])
async def test_smoke_entrypoint_checks_assembled_bundle_and_owned_lifecycle(engine, monkeypatch, tmp_path, archive):
    monkeypatch.setenv("MOZAIKS_GENERATED_APP_RUNTIME_PIN", "f" * 40 if archive else "")

    def wheel(command, **kwargs):
        assert command[1:4] == ["-m", "pip", "wheel"]
        (tmp_path / "wheel/mozaiks-test.whl").write_bytes(b"simulated wheel")

    monkeypatch.setattr(smoke, "subprocess", SimpleNamespace(run=wheel))
    monkeypatch.setenv("MOZAIKS_GENERATED_APP_SMOKE_MONGO_URI", "mongodb://must-stay-out-of-receipt")
    monkeypatch.setattr(smoke, "_free_port", lambda: 54321)
    monkeypatch.setattr(smoke, "ThreadingHTTPServer", lambda *_: SimpleNamespace(
        serve_forever=lambda: None, server_close=lambda: None, shutdown=lambda: None,
    ))
    responses = iter([
        {"status": "healthy"},
        {"sections": [{"config": {"api_endpoint": "/api/modules/reports/list_reports"}}]},
        {"reports": [{"id": "report-1", "title": "Readiness", "status": "ready"}]},
    ])
    monkeypatch.setattr(smoke, "_request_json", lambda *a, **k: (200, next(responses)))
    await smoke.test_materialized_generated_app_image_boots_and_serves_runtime(tmp_path)
    (state, receipt), = _records().values()
    assert state == "warm" and receipt["outcome"] == "passed"
    assert receipt["logical"] == "Images 77GB" and receipt["free"]["docker"] == engine.free
    assert len(receipt["bundle"]) == 64 and len(receipt["revision"]) == 40
    assert "must-stay-out" not in json.dumps(receipt)
    runtime = "archive:" + "f" * 40 if archive else "wheel:" + hashlib.sha256(b"simulated wheel").hexdigest()
    assert receipt["runtime"] == runtime
    assert receipt["image"] in engine.images and engine.deleted == [receipt["container"]]
    assert any("--build-context" in call for call in engine.calls)


@pytest.mark.parametrize("mode", ["low", "unknown", "context", "invalid", "unavailable"])
async def test_docker_entrypoints_refuse_before_work(engine, tmp_path, monkeypatch, mode, capsys):
    if mode == "low":
        monkeypatch.setenv("MOZAIKS_TEST_RESERVE_GIB", "17")
        monkeypatch.setenv("MOZAIKS_TEST_PEAK_GIB", "10")
        engine.free = 26 * guard._GIB
    elif mode == "unknown":
        monkeypatch.setattr(guard, "_free", lambda *_: (_ for _ in ()).throw(OSError("unknown drive")))
    elif mode == "invalid":
        monkeypatch.setenv("MOZAIKS_TEST_PEAK_GIB", "0")
    elif mode == "unavailable":
        engine.daemon = ""
    else:
        monkeypatch.setenv("DOCKER_CONTEXT", "remote")
    monkeypatch.setattr(smoke, "_assemble_from_payload", lambda: pytest.fail("materialization started"))
    monkeypatch.setenv("MOZAIKS_RUN_REPO_HOST_DOCKER_SMOKE", "1")
    monkeypatch.setenv("MOZAIKS_RUN_DOCKER_RECOVERY_SMOKE", "1")
    monkeypatch.setattr(smoke, "_interrupt_smoke", lambda *_: pytest.fail("child started before admission"))
    with pytest.raises((guard.GuardError, OSError, ValueError)):
        smoke.test_ci_docker_interruption(tmp_path, capsys, "term")
    with pytest.raises((guard.GuardError, OSError, ValueError)):
        smoke.test_repo_host_image_serves_health()
    with pytest.raises((guard.GuardError, OSError, ValueError)):
        await smoke.test_materialized_generated_app_image_boots_and_serves_runtime(tmp_path)
    with pytest.raises((guard.GuardError, OSError, ValueError)):
        with IsolatedJourneySupervisor.docker_journey(timeout_seconds=10, workspace=tmp_path):
            pytest.fail("journey started")
    assert not engine.images and not engine.deleted
    assert not any(call[0] in ("build", "run", "pull") for call in engine.calls)


@pytest.mark.parametrize("mode", ["inherit", "empty", "explicit"])
def test_journey_marks_only_its_children_without_broadening_env(engine, tmp_path, monkeypatch, mode):
    marker = "MOZAIKS_RUN_STUDIO_DOCKER_TEST"
    monkeypatch.delenv("MOZAIKS_RUN_GENERATED_APP_DOCKER_SMOKE")
    monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("PARENT_CANARY", "parent")
    env = None if mode == "inherit" else {}
    if mode == "explicit":
        env = {marker: "0", marker.lower(): "0", "CHILD_CANARY": "child"}
    original = env.copy() if env is not None else None
    probe = f"""
import os
marker = {marker!r}
assert [(k, v) for k, v in os.environ.items() if k.upper() == marker] == [(marker, '1')]
assert os.environ.get('PARENT_CANARY') == {("parent" if mode == "inherit" else None)!r}
assert os.environ.get('CHILD_CANARY') == {("child" if mode == "explicit" else None)!r}
"""
    monkeypatch.delenv("CHILD_CANARY", raising=False)
    with IsolatedJourneySupervisor.docker_journey(timeout_seconds=15, workspace=tmp_path) as (owner, _):
        assert owner.wait(owner.start("probe", [sys.executable, "-I", "-S", "-c", probe], env=env)) == 0
        assert marker not in os.environ and env == original
    assert owner.cleanup_verified and marker not in os.environ


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt, asyncio.CancelledError])
def test_journey_stops_processes_before_cleanup_even_on_cancellation(engine, tmp_path, error):
    with pytest.raises(error):
        with IsolatedJourneySupervisor.docker_journey(timeout_seconds=10, workspace=tmp_path) as (owner, run):
            service = owner.start("stub", [sys.executable, "-c", "import time; time.sleep(30)"], service=True)
            image, container = _allocate(run, tmp_path)
            raise error()
    assert owner.cleanup_verified and service._root.poll() is not None
    assert engine.deleted == [container, image]
    assert _records()[run.run_id][0] == "closed"


def test_shared_lock_keeps_live_owner_even_if_old(engine, tmp_path):
    with IsolatedJourneySupervisor.docker_journey(timeout_seconds=10, workspace=tmp_path) as (_, run):
        _, container = _allocate(run, tmp_path)
        with pytest.raises(guard.GuardError, match="host lease"), _run(tmp_path):
            pytest.fail("overlapping run")
        assert container in engine.containers and engine.deleted == []
    assert engine.deleted == [container]


def test_cache_keeps_one_small_image_and_never_touches_foreign_objects(engine, tmp_path):
    foreign = "sha256:" + "c" * 64
    engine.images[foreign] = [foreign, {}, ["user:latest"], 42]
    engine.containers["a" * 64] = ["a" * 64, {}, "/user", foreign, [{"Type": "volume"}]]
    with _run(tmp_path) as first:
        old, _ = _allocate(first, tmp_path)
    with _run(tmp_path) as second:
        warm, _ = _allocate(second, tmp_path)
    engine.size = 3 * guard._GIB
    with _run(tmp_path) as third:
        oversized, _ = _allocate(third, tmp_path)
    assert set(engine.images) == {foreign, warm}
    assert set(engine.containers) == {"a" * 64}
    assert old in engine.deleted and oversized in engine.deleted


@pytest.mark.parametrize("bad", ["label", "alias", "daemon", "mount", "id", "stop"])
def test_foreign_or_unverified_resources_are_preserved(engine, tmp_path, bad):
    with pytest.raises(guard.GuardError), _run(tmp_path) as run:
        image, container = _allocate(run, tmp_path)
        if bad == "label":
            engine.containers[container][1] = {guard._LABEL: "foreign"}
        elif bad == "alias":
            engine.images[image][2].append("user:latest")
        elif bad == "daemon":
            engine.daemon = "d" * 36
        elif bad == "id":
            engine.containers[container][0] = "c" * 64
        elif bad == "stop":
            run._processes_stopped(False)
        else:
            engine.containers[container][-1] = [{"Type": "volume"}]
    assert engine.deleted == ([container] if bad == "alias" else [])
    assert _records()[run.run_id][0] == "pending"


@pytest.mark.parametrize("failure", ["error", "visible", "evidence"])
def test_unconfirmed_removal_or_unsaved_evidence_blocks_success(engine, tmp_path, monkeypatch, failure):
    with pytest.raises((guard.GuardError, OSError)), _run(tmp_path) as run:
        image, container = _allocate(run, tmp_path)
        if failure == "evidence":
            monkeypatch.setattr(guard, "_save", lambda *_: (_ for _ in ()).throw(OSError("receipt failed")))
        engine.removal = failure
    assert not engine.deleted and image in engine.images and container in engine.containers
    assert _records()[run.run_id][0] == "pending"


@pytest.mark.parametrize("live", [False, True])
def test_restart_requires_lock_and_absent_prior_supervisor(engine, tmp_path, monkeypatch, live):
    with pytest.raises(guard.GuardError), _run(tmp_path) as old:
        image, container = _allocate(old, tmp_path)
        engine.removal = "error"
        raise RuntimeError("unwind")
    engine.removal = "ok"
    def probe(pid, sig):
        assert (pid, sig) == (os.getpid(), 0)
        if not live:
            raise ProcessLookupError
    monkeypatch.setattr(guard.os, "kill", probe)
    if live:
        with pytest.raises(guard.GuardError, match="live or reused"), _run(tmp_path):
            pytest.fail("no new test")
        assert not engine.deleted
    else:
        with _run(tmp_path):
            assert engine.deleted == [container, image]
        assert _records()[old.run_id][0] == "closed"


@pytest.mark.parametrize("job", ["infra-build", "acp-isolation-proof"])
def test_hosted_preflight_precedes_first_docker_operation(engine, job):
    steps = yaml.safe_load((guard._REPO / ".github/workflows/ci.yml").read_text())["jobs"][job]["steps"]
    gate, = (i for i, step in enumerate(steps) if "python -m scripts._docker_test_run" in step.get("run", ""))
    for i, step in enumerate(steps):
        command = step.get("run", "")
        if any(token in command for token in ("docker ", "mongo_service.sh", "pull_public_image.sh")):
            assert gate < i
        if "docker build " in command:
            assert "docker build --builder default " in command
    if job == "infra-build":
        assert "mozaiks-repo-host-smoke" not in str(steps)
        assert not any("docker rm" in step.get("run", "") for step in steps)
        assert any(step.get("env", {}).get("MOZAIKS_RUN_REPO_HOST_DOCKER_SMOKE") == "1" for step in steps)
        proof, = [step for step in steps if step.get("env", {}).get("MOZAIKS_RUN_DOCKER_RECOVERY_SMOKE") == "1"]
        assert "--reruns 0" in proof["run"] and "tests/test_generated_app_container_smoke.py" in proof["run"]
        assert all(f"test_ci_docker_interruption[{mode}]" in proof["run"] for mode in ("term", "kill"))
    guard.ci_preflight()
    assert ("buildx", "inspect", "default") in engine.calls
    assert not any(a[0] in ("build", "run", "pull") for a in engine.calls)


@pytest.mark.parametrize("mode", ["env", "node", "driver", "duplicate", "unhealthy"])
def test_builder_must_be_the_single_running_native_daemon(engine, monkeypatch, mode):
    if mode == "env":
        monkeypatch.setenv("BUILDX_BUILDER", "other")
    elif mode == "node":
        engine.builder = engine.builder.replace("Endpoint: default", "Endpoint: other")
    elif mode == "driver":
        engine.builder = engine.builder.replace("Driver: docker", "Driver: docker-container")
    elif mode == "duplicate":
        engine.builder += "\nEndpoint: other"
    else:
        engine.builder = engine.builder.replace("running", "stopped")
    with pytest.raises(guard.GuardError):
        guard.ci_preflight()
    assert not any(a[0] in ("build", "run", "pull") for a in engine.calls)


@pytest.mark.parametrize("disk", ["low", "unknown", "separate_containerd"])
def test_healthy_temp_never_masks_low_or_unknown_daemon_volume(disk, tmp_path, monkeypatch):
    monkeypatch.delenv("DOCKER_CONFIG", raising=False)
    root = tmp_path / "backing"
    root.mkdir()
    fake = Engine()
    monkeypatch.setattr(guard, "_STATE", tmp_path / "private")
    monkeypatch.setattr(guard._Docker, "command", lambda _, *a, **k: fake.command(*a, **k))
    stores = {"docker": tmp_path, "containerd": root} if disk == "separate_containerd" else {"docker": root}
    monkeypatch.setattr(guard._Docker, "identity", lambda self: (_DAEMON, stores))

    def usage(path):
        if path == root and disk == "unknown":
            raise OSError("unavailable backing drive")
        return SimpleNamespace(free=(2 if path == root else 100) * guard._GIB)

    monkeypatch.setattr(guard.shutil, "disk_usage", usage)
    with pytest.raises((guard.GuardError, OSError)):
        guard.ci_preflight()
    assert not any(a[0] in ("build", "run", "pull") for a in fake.calls)


def test_unknown_allocation_stays_pending_instead_of_guessing(engine, tmp_path, monkeypatch):
    command = engine.command
    def interrupted(*args, **kwargs):
        if args[0] == "run":
            raise KeyboardInterrupt()
        return command(*args, **kwargs)
    monkeypatch.setattr(engine, "command", interrupted)
    with pytest.raises(guard.GuardError, match="Unresolved"), _run(tmp_path) as run:
        _allocate(run, tmp_path)
    assert not engine.deleted
    state, record = _records()[run.run_id]
    assert state == "pending" and record["allocating"] == "container"


def test_no_image_deletion_while_another_container_references_it(engine, tmp_path):
    with _run(tmp_path) as first:
        image, _ = _allocate(first, tmp_path)
    engine.containers["e" * 64] = ["e" * 64, {}, "/foreign", image, []]
    with pytest.raises(guard.GuardError, match="in use"), _run(tmp_path) as second:
        _allocate(second, tmp_path)
    assert image in engine.images and "e" * 64 in engine.containers


def test_termination_restores_default_and_cleans_owned_ids(engine, tmp_path, monkeypatch):
    before = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        with pytest.raises(SystemExit), _run(tmp_path) as run:
            image, container = _allocate(run, tmp_path)
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        assert engine.deleted == [container, image]
        assert _records()[run.run_id][1]["outcome"] == "cancelled"
    finally:
        signal.signal(signal.SIGTERM, before)


def test_torn_receipt_does_not_imply_shutdown(engine, tmp_path):
    with pytest.raises(guard.GuardError), _run(tmp_path) as run:
        _allocate(run, tmp_path)
        run._processes_stopped(False)
    _, evidence = _records()[run.run_id]
    del evidence["processes_stopped"]
    with closing(sqlite3.connect(guard._STATE / "runs.db")) as db:
        db.execute("UPDATE runs SET evidence=?", (json.dumps(evidence),))
        db.commit()
    with pytest.raises(guard.GuardError, match="Incomplete"), _run(tmp_path):
        pytest.fail("incomplete receipt admitted")
    assert not engine.deleted


def test_ci_checks_same_private_configuration_used_for_builds(engine, tmp_path, monkeypatch):
    config = tmp_path / "job-config"
    config.mkdir(mode=0o700)
    monkeypatch.setenv("DOCKER_CONFIG", str(config))
    original = guard._Docker.command

    def verify(docker, *args, **kwargs):
        assert docker.prefix == ["docker", "--config", str(config), "--host", "unix:///var/run/docker.sock"]
        return original(docker, *args, **kwargs)

    monkeypatch.setattr(guard._Docker, "command", verify)
    guard.ci_preflight()
    (config / "config.json").write_text("{}")
    with pytest.raises(guard.GuardError, match="private Docker config"):
        guard.ci_preflight()


def test_native_only_refuses_desktop_and_ambiguous_containerd():
    with pytest.raises(guard.GuardError):
        guard._native_store("/var/lib/docker", "docker-desktop", "kernel", "overlay2")
    with pytest.raises(guard.GuardError):
        guard._native_store("/var/lib/docker", os.uname().nodename, os.uname().release, "unknown")


def test_disallow_unsupported_containerd_layout(monkeypatch):
    monkeypatch.setattr(guard.subprocess, "check_output", lambda *a, **k: "123")
    monkeypatch.setattr(Path, "read_bytes", lambda _: b"/usr/bin/containerd\0--root\0/different\0")
    with pytest.raises(guard.GuardError, match="Unknown containerd"):
        guard._containerd_store("/run/containerd/containerd.sock")


def test_run_rejects_unmanaged_mount(engine, tmp_path):
    with pytest.raises(guard.GuardError, match="Only host"), _run(tmp_path) as run:
        run.build(tmp_path)
        run.start(["--volume", "persistent-data:/data"])
    assert not engine.containers and not engine.images


def test_repo_host_smoke_retains_foreign_name_and_checks_own_ids(engine, monkeypatch):
    monkeypatch.setenv("MOZAIKS_RUN_REPO_HOST_DOCKER_SMOKE", "1")
    foreign = "d" * 64
    engine.containers[foreign] = [foreign, {}, "/mozaiks-repo-host-smoke", "foreign", []]
    monkeypatch.setattr(smoke, "_request_json", lambda *_: (200, {"status": "healthy"}))
    smoke.test_repo_host_image_serves_health()
    (state, record), = _records().values()
    assert state == "warm" and record["runtime"] == "checkout:" + record["revision"]
    assert set(engine.containers) == {foreign}
    assert engine.deleted == [record["container"]]
    assert any("--network" in call and "host" in call for call in engine.calls)
    assert any(any(arg.endswith("/infra/docker/Dockerfile") for arg in call) for call in engine.calls)


def test_closed_supervisor_cannot_allocate(engine, tmp_path):
    with IsolatedJourneySupervisor.docker_journey(timeout_seconds=10, workspace=tmp_path) as (owner, run):
        owner.close()
        with pytest.raises(JourneyProcessError):
            _allocate(run, tmp_path)
    assert not engine.timeouts


def test_work_commands_use_supervisor_budget(engine, tmp_path):
    with IsolatedJourneySupervisor.docker_journey(timeout_seconds=10, workspace=tmp_path) as (_, run):
        _allocate(run, tmp_path)
    assert len(engine.timeouts) == 2 and all(0 < timeout <= 10 for timeout in engine.timeouts)


@pytest.mark.parametrize("path", ["buildkit", "overlay2", "io.containerd.snapshotter.v1.overlayfs"])
def test_separate_cache_or_snapshot_mount_is_refused(tmp_path, monkeypatch, path):
    store = tmp_path / "backing drive"
    store.mkdir()
    mountpoint = str(store / path).replace(" ", r"\040")
    monkeypatch.setattr(Path, "exists", lambda *_: True)
    monkeypatch.setattr(Path, "read_text", lambda *_: f"1 2 3:4 / {mountpoint} rw - ext4 /dev/vdb rw")
    with pytest.raises(guard.GuardError, match="submount"):
        guard._block_store(store)


def test_containerd_plugin_path_override_refused(monkeypatch):
    monkeypatch.setattr(guard.subprocess, "check_output", lambda *a, **k: "123")
    monkeypatch.setattr(Path, "read_bytes", lambda _: b"/usr/bin/containerd\0")
    monkeypatch.setattr(Path, "read_text", lambda _: '[plugins."overlayfs"]\nroot_path="/other"')
    with pytest.raises(guard.GuardError, match="storage configuration"):
        guard._containerd_store("/run/containerd/containerd.sock")


def test_active_container_views_do_not_hide_storage_or_prevent_cleanup(tmp_path, monkeypatch):
    mounts = [
        ("overlay2/layer/merged", "overlay"),
        (f"containers/{'d' * 64}/mounts/shm", "tmpfs"),
        (f"rootfs/overlayfs/{'e' * 64}", "overlay"),
    ]
    text = "\n".join(f"1 2 3:4 / {tmp_path}/{path} rw - {fs} device rw" for path, fs in mounts)
    monkeypatch.setattr(Path, "exists", lambda *_: True)
    monkeypatch.setattr(Path, "read_text", lambda *_: text)
    assert guard._block_store(tmp_path) == tmp_path


def test_reject_foreign_id_in_build_result(engine, tmp_path, monkeypatch):
    command = engine.command

    def mismatched(*args, **kwargs):
        if args[:4] == ("image", "inspect", "--format", "{{.Id}}"):
            return "sha256:" + "9" * 64
        return command(*args, **kwargs)

    monkeypatch.setattr(engine, "command", mismatched)
    with pytest.raises(guard.GuardError, match="build receipt"), _run(tmp_path) as run:
        _allocate(run, tmp_path)
    assert not engine.deleted and not engine.containers


def test_controlled_docker_command_hides_env_and_redacts_errors(monkeypatch):
    def timeout(command, **kwargs):
        assert command[0:5] == ["docker", "--config", "/private", "--host", "unix:///var/run/docker.sock"]
        assert "DOCKER_CONTEXT" not in kwargs["env"] and "OPENAI_API_KEY" not in kwargs["env"]
        raise guard.subprocess.TimeoutExpired(command, 5)

    monkeypatch.setattr(guard.subprocess, "run", timeout)
    with pytest.raises(guard.GuardError, match="timed out") as exc:
        guard._Docker("/private").command("run", "--env", "sensitive-placeholder")
    assert "sensitive-placeholder" not in str(exc.value)


def test_expiry_during_receipt_write_never_dispatches(engine, tmp_path, monkeypatch):
    save = guard._save
    with pytest.raises(TimeoutError), IsolatedJourneySupervisor.docker_journey(
        timeout_seconds=10, workspace=tmp_path,
    ) as (owner, run):
        def expire_after_save(db, receipt, state="pending"):
            save(db, receipt, state)
            if receipt.allocating == "image":
                owner._deadline = 0.0

        monkeypatch.setattr(guard, "_save", expire_after_save)
        _allocate(run, tmp_path)
    assert not engine.timeouts
    state, receipt = _records()[run.run_id]
    assert state == "closed" and receipt["allocating"] == ""


def _shared_engine(fake, patch, workspace):
    """Share only simulated inventory between the real spawned owner and its parent."""
    inventory = workspace / "inventory.json"
    sentinel = "e" * 64
    fake.containers[sentinel] = [sentinel, {}, "/mozaiks-ci-mongodb", "sha256:" + "f" * 64, []]

    def command(_, *args, **kwargs):
        if inventory.exists():
            fake.images, fake.containers = json.loads(inventory.read_text())
        if args[:3] == ("container", "inspect", "--format"):
            if args[-1] == "mozaiks-ci-mongodb":
                assert sentinel in fake.containers
                return f"{sentinel} initial true"
            if args[3] == "{{.State.Running}}":
                assert args[-1] in fake.containers
                return "true"
        result = fake.command(*args, **kwargs)
        if args[0] in ("build", "run") or args[1] == "rm":
            inventory.write_text(json.dumps([fake.images, fake.containers]))
        return result

    patch.setattr(guard, "_STATE", workspace / "private")
    patch.setattr(guard, "_native_store", lambda *_: workspace)
    patch.setattr(guard, "_free", lambda *_: {"docker": fake.free})
    patch.setattr(guard._Docker, "command", command)


def _hold_simulated_smoke(workspace, ready):
    with pytest.MonkeyPatch.context() as patch:
        _shared_engine(Engine(), patch, workspace)
        smoke._hold_smoke(workspace, ready)


@pytest.mark.parametrize("mode", ["term", "kill"])
def test_spawned_controller_interruption(engine, monkeypatch, tmp_path, capsys, mode):
    # Spawn copies sys.path. Prior workflow loads can put AppGenerator's
    # tools/platform ahead of the stdlib platform module used by uuid.
    monkeypatch.syspath_prepend(sysconfig.get_path("stdlib"))
    _shared_engine(engine, monkeypatch, tmp_path)
    monkeypatch.setenv("MOZAIKS_RUN_DOCKER_RECOVERY_SMOKE", "1")
    monkeypatch.setattr(smoke, "_hold_smoke", _hold_simulated_smoke)
    # Simulated receipts stay captured, never presented as hosted proof.
    monkeypatch.setattr(capsys, "disabled", nullcontext)
    smoke.test_ci_docker_interruption(tmp_path, capsys, mode)
    output = capsys.readouterr().out
    (state, record), = [(s, r) for s, r in _records().values() if r["container"]]
    assert state == "closed" and record["outcome"] == ("cancelled" if mode == "term" else "interrupted")
    digest = hashlib.sha256(f"{record['run']} {record['image']} {record['container']}".encode()).hexdigest()
    assert f"ids_sha256={digest} outcome={record['outcome']}" in output
    assert record["container"] not in output and record["image"] not in output
    assert engine.deleted == ([] if mode == "term" else [record["container"], record["image"]])
    assert set(engine.containers) == {"e" * 64} and not engine.images
