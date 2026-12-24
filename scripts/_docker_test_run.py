"""Admission and cleanup for one disposable image/container in a trusted Linux test host."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path

from mozaiksai.core.adapters.local_docker_cli import _docker_cli_env, _docker_prefix

_GIB = 1024**3
_LABEL = "org.mozaiks.acceptance.run"
_IMAGE = "mozaiks-generated-app-smoke"
_STATE = Path("/var/tmp/mozaiks-docker-acceptance")
_REPO = Path(__file__).resolve().parents[1]


class GuardError(RuntimeError):
    """Storage, ownership or verified cleanup could not be established."""


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise GuardError(reason)


def _budget(name: str, default: int) -> int:
    value = os.environ.get(name, str(default))
    _require(bool(re.fullmatch(r"[1-9][0-9]{0,5}", value)), f"Invalid {name}")
    return int(value) * _GIB


def _native_store(root: str, name: str, kernel: str, driver: str) -> Path:
    # A socket mounted in a container, Desktop VM or WSL does not identify the host disk.
    _require(
        sys.platform == "linux" and name == os.uname().nodename and kernel == os.uname().release
        and "microsoft" not in kernel.lower() and driver in {"overlay2", "overlayfs"}
        and Path(root).is_absolute() and Path("/var/run/docker.sock").is_socket()
        and not Path("/.dockerenv").exists(),
        "Cannot verify native Docker backing volume",
    )
    return _block_store(Path(root))


def _block_store(path: Path) -> Path:
    store = path.resolve(strict=True)
    device = store.stat().st_dev
    _require(store.is_dir() and Path(f"/sys/dev/block/{os.major(device)}:{os.minor(device)}").exists(),
             "Docker storage is not on a known local block device")
    # Live container views can sit under the storage directory.
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        target = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4]))
        if store in target.parents:
            relative = target.relative_to(store).as_posix()
            fs = line.split(" - ", 1)[1].split()[0]
            view = fs == "overlay" and re.fullmatch(
                "overlay2/[^/]+/merged|rootfs/overlayfs/[0-9a-f]{64}", relative,
            )
            shm = fs == "tmpfs" and re.fullmatch("containers/[0-9a-f]{64}/mounts/shm", relative)
            _require(bool(view or shm), "Separate Docker submount is unsupported")
    return store


def _containerd_store(address: str) -> Path:
    """Only stock local containerd, whose data root can differ from DockerRootDir."""
    pid = subprocess.check_output(
        ["systemctl", "show", "--property=MainPID", "--value", "containerd.service"],
        timeout=5, text=True,
    ).strip()
    _require(bool(re.fullmatch("[1-9][0-9]*", pid)), "No live containerd service")
    argv = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    _require(argv == [b"/usr/bin/containerd"] and address in (
        "/run/containerd/containerd.sock", "/var/run/containerd/containerd.sock",
    ), "Unknown containerd service or socket")
    config = Path("/etc/containerd/config.toml")
    try:
        settings = tomllib.loads(config.read_text())
    except FileNotFoundError:
        settings = {}
    root = Path(settings.get("root", "/var/lib/containerd"))
    plugins = settings.get("plugins", {}).values()
    _require(root.is_absolute() and not settings.get("imports") and not settings.get("proxy_plugins")
             and not any(plugin.get("root_path") for plugin in plugins),
             "Unknown containerd storage configuration")
    return _block_store(root)


def _free(stores: dict[str, Path], workspace: Path) -> dict[str, int]:
    paths = {**stores, "workspace": workspace, "temp": Path(tempfile.gettempdir()), "receipts": _STATE}
    return {key: shutil.disk_usage(path.resolve(strict=True)).free for key, path in paths.items()}


def _require_test_host() -> None:
    _require(
        sys.platform == "linux",
        "Automated Docker test blocked. Docker Desktop storage identity is unverified. "
        "Arrange an attended read-only check binding the local daemon and builder to the exact "
        "VHDX and its physical backing volume, including free space for test growth and reserve. "
        "Use the guarded native Linux runner until that binding can be verified.",
    )


@contextmanager
def _exclusive() -> Iterator[sqlite3.Connection]:
    import fcntl

    _STATE.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(_STATE, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        _require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "Unsafe Docker receipt directory")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise GuardError("Another Docker test holds the host lease") from exc
        with closing(sqlite3.connect(_STATE / "runs.db", isolation_level=None)) as db:
            db.execute("PRAGMA synchronous=EXTRA")
            db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, state TEXT, evidence TEXT)")
            yield db
    finally:
        os.close(fd)


@dataclass
class _Receipt:
    run: str
    daemon: str
    revision: str
    pid: int
    started: int
    free: dict[str, int]
    logical: str
    required: int
    outcome: str = "running"
    processes_stopped: bool = True
    runtime: str = ""
    bundle: str = ""
    image: str = ""
    container: str = ""
    allocating: str = ""


def _save(db: sqlite3.Connection, record: _Receipt, state: str = "pending") -> None:
    db.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?)",
               (record.run, state, json.dumps(asdict(record), sort_keys=True)))


def _read(db: sqlite3.Connection, state: str, daemon: str) -> _Receipt | None:
    rows = db.execute("SELECT id, evidence FROM runs WHERE state=? LIMIT 2", (state,)).fetchall()
    if not rows:
        return None
    _require(len(rows) == 1, "Conflicting Docker receipts")
    key, payload = rows[0]
    values = json.loads(payload)
    _require(isinstance(values, dict) and values.keys() == _Receipt.__annotations__.keys(),
             "Incomplete Docker receipt")
    record = _Receipt(**values)
    _require(
        record.daemon == daemon and key == record.run and bool(re.fullmatch("[0-9a-f]{32}", key))
        and type(record.pid) is int and record.pid > 0 and record.processes_stopped is True
        and bool(re.fullmatch("[0-9a-f]{40}", record.revision))
        and (not record.image or _valid_id("image", record.image))
        and (not record.container or _valid_id("container", record.container))
        and record.allocating in ("", "image", "container")
        and record.outcome in ("running", "passed", "failed", "cancelled", "interrupted"),
        "Unverified daemon, process shutdown or Docker receipt",
    )
    return record


class _Docker:
    def __init__(self, config: str) -> None:
        self.prefix = _docker_prefix(config)

    def command(self, *args: str, timeout: float = 15) -> str:
        try:
            result = subprocess.run(
                [*self.prefix, *args], env={**_docker_cli_env(), "BUILDX_METADATA_PROVENANCE": "disabled"},
                capture_output=True, text=True, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            raise GuardError(f"Docker {args[0]} timed out") from None
        # Commands and daemon error bodies may include app environment values.
        if result.returncode:
            raise GuardError(f"Docker {args[0]} failed (exit {result.returncode})")
        return result.stdout.strip()

    def identity(self) -> tuple[str, dict[str, Path]]:
        fmt = "\t".join("{{." + key + "}}" for key in ("ID", "DockerRootDir", "Name", "KernelVersion", "Driver"))
        daemon, root, name, kernel, driver = self.command("info", "--format", fmt).split("\t")
        _require(bool(re.fullmatch(r"[0-9A-Za-z:-]{12,128}", daemon)), "Missing Docker daemon identity")
        stores = {"docker": _native_store(root, name, kernel, driver)}
        if driver == "overlayfs":
            stores["containerd"] = _containerd_store(self.command("info", "--format", "{{.Containerd.Address}}"))
        return daemon, stores

    def check_builder(self) -> None:
        # Inspect without --bootstrap. The Docker driver shares the selected daemon's disk.
        report = self.command("buildx", "inspect", "default")
        fields = re.findall(r"(?m)^(Driver|Endpoint|Status|Error):[ \t]+(.*)$", report)
        _require(fields == [("Driver", "docker"), ("Endpoint", "default"), ("Status", "running")],
                 "BuildKit does not resolve to the running local Docker driver")

    def owned(self, r: _Receipt, kind: str) -> int | None:
        """Return logical size (zero for containers) or positively confirmed absence."""
        target = r.image if kind == "image" else r.container
        _check_id(kind, target)
        _require(self.identity()[0] == r.daemon, "Docker daemon changed")
        listed = self.command(kind, "ls", "--all", "--no-trunc", "--quiet").splitlines()
        if target not in listed:
            _require(all(_valid_id(kind, item) for item in listed), "Ambiguous Docker inventory")
            return None
        fields = ["Id", "Config.Labels", "RepoTags", "Size"] if kind == "image" else [
            "Id", "Config.Labels", "Name", "Image", "Mounts",
        ]
        fmt = "[" + ",".join("{{json ." + field + "}}" for field in fields) + "]"
        actual, labels, name, extra, *mounts = json.loads(self.command(kind, "inspect", "--format", fmt, target))
        _require(actual == target and labels.get(_LABEL) == r.run, "Docker resource ownership changed")
        if kind == "image":
            _require(name == [f"{_IMAGE}:{r.run}"] and type(extra) is int and extra > 0,
                     "Image is aliased or its size is unknown")
            return int(extra)
        _require(name == f"/{_IMAGE}-{r.run}" and extra == r.image and mounts == [[]],
                 "Container name, image or mounts changed")
        return 0

    def remove(self, r: _Receipt, kind: str) -> None:
        if self.owned(r, kind) is None:
            return
        if kind == "container":
            self.command("container", "rm", "--force", r.container)
        else:
            _require(not self.command("container", "ls", "--all", "--quiet", "--filter", "ancestor=" + r.image),
                     "Image still in use; preserving it")
            self.command("image", "rm", "--no-prune", r.image)
        for delay in (0.0, 0.2, 0.5):
            time.sleep(delay)
            if self.owned(r, kind) is None:
                return
        raise GuardError("Docker removal unconfirmed")


def _valid_id(kind: str, value: str) -> bool:
    prefix = "sha256:" if kind == "image" else ""
    return bool(re.fullmatch(prefix + r"[0-9a-f]{64}", value))


def _check_id(kind: str, value: str) -> None:
    _require(_valid_id(kind, value), f"Missing or invalid Docker {kind} ID")


def _id_file(r: _Receipt, kind: str) -> Path:
    return _STATE / f"{r.run}.{kind}"


def _bind(r: _Receipt, docker: _Docker) -> None:
    if r.allocating:
        file = _id_file(r, r.allocating)
        _require(file.is_file() and not file.is_symlink(), "Unresolved Docker allocation; retain for review")
        value = file.read_text().strip()
        if r.allocating == "image":
            # With the containerd store the local ID can be the manifest rather than the config.
            metadata = json.loads(value)
            value = docker.command("image", "inspect", "--format", "{{.Id}}", f"{_IMAGE}:{r.run}")
            _require(value in (metadata.get("containerimage.digest"), metadata.get("containerimage.config.digest")),
                     "Local image ID does not match build receipt")
        _check_id(r.allocating, value)
        setattr(r, r.allocating, value)
        r.allocating = ""


def _finish(db: sqlite3.Connection, docker: _Docker, r: _Receipt) -> None:
    # The durable evidence write is a hard barrier to every destructive call.
    _save(db, r)
    _require(r.processes_stopped, "Supervisor shutdown unconfirmed; preserving Docker resources")
    if r.allocating:
        _bind(r, docker)
        _save(db, r)
    if r.container:
        _check_id("image", r.image)
        docker.remove(r, "container")
    if r.image:
        size = docker.owned(r, "image")
        if size is not None and r.outcome == "passed" and size <= 2 * _GIB:
            warm = _read(db, "warm", r.daemon)
            if warm:
                _require(warm.outcome == "passed" and not warm.allocating, "Invalid cache receipt")
                docker.remove(warm, "image")
                _save(db, warm, "closed")
            _save(db, r, "warm")
            return
        docker.remove(r, "image")
    _save(db, r, "closed")


def _reconcile(db: sqlite3.Connection, docker: _Docker, daemon: str) -> None:
    _require(db.execute("SELECT 1 FROM runs WHERE state NOT IN ('pending','closed','warm') OR state IS NULL LIMIT 1").fetchone() is None,
             "Unknown Docker receipt state")
    old = _read(db, "pending", daemon)
    if old:
        try:
            os.kill(old.pid, 0)
        except ProcessLookupError:
            if old.outcome == "running":
                old.outcome = "interrupted"
            _finish(db, docker, old)
        else:
            raise GuardError("Prior supervisor PID is live or reused; preserved Docker resources")


class DockerTestRun:
    """One built image and an optional disposable container. No volume cleanup."""

    def __init__(self, db: sqlite3.Connection, docker: _Docker, receipt: _Receipt) -> None:
        self._db, self._docker, self._receipt = db, docker, receipt
        self._remaining: Callable[[], float] | None = None
        self._repo_host = False

    @property
    def run_id(self) -> str:
        return self._receipt.run

    def record_runtime(self, revision: str, wheels: list[Path]) -> None:
        if revision:
            _require(bool(re.fullmatch("[0-9a-f]{40}", revision)) and not wheels, "Invalid archive pin")
            self._receipt.runtime = "archive:" + revision
        else:
            wheel, = wheels
            with wheel.open("rb") as stream:
                self._receipt.runtime = "wheel:" + hashlib.file_digest(stream, "sha256").hexdigest()
        _save(self._db, self._receipt)

    def _supervised(self, remaining: Callable[[], float]) -> None:
        self._remaining = remaining
        self._processes_stopped(False)

    def _processes_stopped(self, verified: bool) -> None:
        self._receipt.processes_stopped = verified
        _save(self._db, self._receipt)

    def _allocate(self, kind: str, args: list[str], timeout: int) -> str:
        r = self._receipt
        _require(not r.allocating and not getattr(r, kind), "Allocation already attempted")
        _require(self._docker.identity()[0] == r.daemon, "Docker daemon changed")
        r.allocating = kind
        _save(self._db, r)
        try:
            # The durable write may have outlasted the controller's deadline.
            limit = min(timeout, self._remaining()) if self._remaining else timeout
        except BaseException:
            r.allocating = ""
            _save(self._db, r)
            raise
        self._docker.command(*args, timeout=limit)
        _bind(r, self._docker)
        _save(self._db, r)
        _require(self._docker.owned(r, kind) is not None, "Docker allocation not verified")
        return str(getattr(r, kind))

    def build(self, context: Path, *, mirror_python: bool = False, repo_host: bool = False) -> str:
        self._docker.check_builder()
        r = self._receipt
        _require(not r.image, "Image already allocated")
        if repo_host:
            _require(context == _REPO, "Expected repository checkout for the CI host")
            r.runtime = "checkout:" + r.revision
            self._repo_host = True
        else:
            digest = hashlib.sha256()
            for path in sorted(context.rglob("*")):
                if path.is_file():
                    digest.update(path.relative_to(context).as_posix().encode() + b"\0")
                    with path.open("rb") as stream:
                        digest.update(hashlib.file_digest(stream, "sha256").digest())
            r.bundle = digest.hexdigest()
        options = [
            "--add-host=host.docker.internal:host-gateway",
            "--build-context",
            "python:3.13-slim=docker-image://public.ecr.aws/docker/library/python:3.13-slim",
        ] if mirror_python or repo_host else []
        if repo_host:
            options.extend(["-f", str(_REPO / "infra/docker/Dockerfile")])
        return self._allocate("image", [
            "build", "--builder", "default", "--metadata-file", str(_id_file(r, "image")), "--label", f"{_LABEL}={r.run}",
            "--tag", f"{_IMAGE}:{r.run}", *options, str(context),
        ], 900)

    def start(self, options: Sequence[str]) -> str:
        r = self._receipt
        _check_id("image", r.image)
        _require(len(options) % 2 == 0 and all(k in ("--add-host", "--publish", "--env") for k in options[::2]),
                 "Only host, port and environment pairs are supported")
        if self._repo_host:
            options = ["--network", "host", *options]
        return self._allocate("container", [
            "run", "--detach", "--cidfile", str(_id_file(r, "container")),
            "--label", f"{_LABEL}={r.run}", "--name", f"{_IMAGE}-{r.run}", *options, r.image,
        ], 90)

    def container_output(self, operation: str, *args: str) -> str:
        r = self._receipt
        _require(operation in ("logs", "exec") and self._docker.owned(r, "container") is not None,
                 "Missing owned container")
        timeout = min(15.0, self._remaining()) if self._remaining else 15.0
        return self._docker.command(operation, r.container, *args, timeout=timeout)


@contextmanager
def _termination() -> Iterator[None]:
    # Preserve an embedding runner's own handler. Hard kills are reconciled on restart.
    def cancel(signum: int, frame: object) -> None:
        raise SystemExit(128 + signum)

    handle = threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
    if handle:
        signal.signal(signal.SIGTERM, cancel)
    try:
        yield
    finally:
        if handle:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)


@contextmanager
def docker_test_run(*, workspace: Path, peak_gib: int, _ci_config: str | None = None) -> Iterator[DockerTestRun]:
    """Serialize heavy tests through reconciliation, admission and verified teardown."""
    _require_test_host()
    _require(not any(os.environ.get(k) for k in ("DOCKER_HOST", "DOCKER_CONTEXT", "BUILDX_BUILDER", "BUILDKIT_HOST", "DOCKER_BUILDKIT", "BUILDX_CONFIG")),
             "Explicit Docker endpoint or builder is not supported")
    with _exclusive() as db, (nullcontext(_ci_config) if _ci_config else tempfile.TemporaryDirectory()) as config:
        docker = _Docker(config)
        daemon, store = docker.identity()
        docker.check_builder()
        required = _budget("MOZAIKS_TEST_RESERVE_GIB", 8) + _budget("MOZAIKS_TEST_PEAK_GIB", peak_gib)
        free = _free(store, workspace)
        logical = docker.command("system", "df", "--format", "{{.Type}} {{.Size}}", timeout=30)
        print(f"Docker logical usage: {logical}\nPhysical free bytes: {free}, required: {required}")
        _require(min(free.values()) >= required, "Insufficient physical capacity for test peak plus reserve")
        _reconcile(db, docker, daemon)
        revision = subprocess.check_output(
            ["git", "-C", str(_REPO), "rev-parse", "--verify", "HEAD"], text=True, timeout=5,
        ).strip()
        _require(bool(re.fullmatch("[0-9a-f]{40}", revision)), "Missing source revision")
        r = _Receipt(uuid.uuid4().hex, daemon, revision, os.getpid(), time.time_ns(), free, logical, required)
        _save(db, r)
        print(f"Docker test {r.run}, source {r.revision}, evidence {_STATE / 'runs.db'}")
        try:
            with _termination():
                yield DockerTestRun(db, docker, r)
        except BaseException as exc:
            r.outcome = "failed" if isinstance(exc, Exception) else "cancelled"
            raise
        else:
            r.outcome = "passed"
        finally:
            _finish(db, docker, r)


def ci_preflight() -> None:
    """The hosted job has its own fresh VM. Admit it before any service pull or build."""
    _require_test_host()
    config = os.environ.get("DOCKER_CONFIG")
    if config:
        path = Path(config)
        _require(path.is_absolute() and not path.is_symlink() and path.stat().st_uid == os.getuid()
                 and not path.stat().st_mode & 0o077 and not any(path.iterdir()),
                 "CI needs a new private Docker config")
    with docker_test_run(workspace=_REPO, peak_gib=10, _ci_config=config):
        pass


if __name__ == "__main__":
    ci_preflight()
