"""The exact Mozaiks commit a generated app must install to run what built it.

An app built by Studio is validated against the Mozaiks runtime that Studio
runs. Its ``requirements.txt`` therefore pins that exact commit as a public
GitHub archive, not a version number that names whatever was published last.

Evidence for the running commit, in order:

1. installed distribution metadata, trusted only when its RECORD locates the
   imported ``mozaiksai`` package: the verified ``_build_revision.json`` that
   setup.py writes, then pip's ``direct_url.json`` for an archive install;
2. a Git checkout whose packaged sources have no uncommitted change.

Anything else is refused by name. The process records its commit at startup,
so an export never pins code the process is not running.

This module is a leaf: it imports only the standard library (httpx lazily), so
``setup.py``-adjacent tooling, the CLI and the hosts can all use it.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

REVISION_FILE = "mozaiksai/_build_revision.json"
REVISION_SCHEMA = "mozaiks.source_revision.v1"
PUBLIC_ARCHIVE_URL = "https://github.com/BlocUnited-LLC/mozaiks/archive/{commit}.zip"
RUNTIME_DISTRIBUTION = "mozaiks"
# What a wheel or sdist is built from: setup.py's package roots, the chat-ui
# package_dir and the build and dependency configuration. Changes outside these
# paths (agent guidance, local scripts) do not change the runtime an app gets.
RUNTIME_SOURCE_PATHS = (
    "mozaiksai",
    "mozaiks",
    "mozaiks_cli",
    "factory_app",
    "logs",
    "web_shell",
    "chat-ui",
    "pyproject.toml",
    "setup.py",
    "MANIFEST.in",
)

RuntimeRevisionCode = Literal[
    "RUNTIME_REVISION_UNKNOWN",
    "RUNTIME_REVISION_DIRTY",
    "RUNTIME_REVISION_UNPUBLISHED",
    "RUNTIME_REVISION_UNVERIFIED",
]
RuntimeRevisionEvidence = Literal["installed_revision_file", "installed_archive_url", "git_checkout"]

RUNTIME_REFUSAL_MESSAGES: dict[str, str] = {
    "RUNTIME_REVISION_UNKNOWN": (
        "Mozaiks cannot confirm which exact version of Mozaiks built this app, so the app cannot be "
        "exported with a matching runtime. Run Studio from a Git checkout of Mozaiks, or from an "
        "install that records its version, and build the app again."
    ),
    "RUNTIME_REVISION_DIRTY": (
        "The Mozaiks code that built this app had changes that were not committed, or it changed "
        "after Studio started. Commit or undo those changes, restart Studio, and build the app again."
    ),
    "RUNTIME_REVISION_UNPUBLISHED": (
        "The exact Mozaiks version this app needs is not available from the Mozaiks repository on "
        "GitHub yet. Once that commit is pushed there, try again."
    ),
    "RUNTIME_REVISION_UNVERIFIED": (
        "Mozaiks could not reach GitHub to confirm that the Mozaiks version this app needs is "
        "available. Check the connection, then try again."
    ),
}
_RETRYABLE = frozenset({"RUNTIME_REVISION_UNPUBLISHED", "RUNTIME_REVISION_UNVERIFIED"})

_COMMIT = re.compile(r"[0-9a-f]{40}")
_ARCHIVE_URL = re.compile(r"https://github\.com/BlocUnited-LLC/mozaiks/archive/([0-9a-f]{40})\.zip")
_MAX_REVISION_BYTES = 512
_GIT_TIMEOUT_SECONDS = 20
_HTTP_TIMEOUT_SECONDS = 10.0
_GIT_ENV_OVERRIDES = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"})
_NAME = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(\[[^\]]*\])?\s*(.*)")
_SPECIFIER_START = ("==", "!=", "<=", ">=", "~=", "<", ">", "@", ";", "(")
_EGG = re.compile(r"#egg=mozaiks(?=$|[\[&\s])", re.IGNORECASE)
_WHEEL_NAME = re.compile(r"mozaiks-[^-/\\\s]+-[^/\\\s]+\.whl", re.IGNORECASE)


class RuntimeRevisionRefused(Exception):
    """The running Mozaiks commit cannot be pinned or fetched; ``code`` names why."""

    def __init__(self, code: str, detail: str = "") -> None:
        if code not in RUNTIME_REFUSAL_MESSAGES:
            raise ValueError(f"Unknown runtime revision refusal: {code}")
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail

    @property
    def message(self) -> str:
        """Plain words for people; never names a local path."""
        return RUNTIME_REFUSAL_MESSAGES[self.code]

    @property
    def retryable(self) -> bool:
        """A later attempt can succeed without rebuilding the app."""
        return self.code in _RETRYABLE


@dataclass(frozen=True)
class RuntimeRevision:
    commit: str
    evidence: RuntimeRevisionEvidence


def runtime_archive_url(commit: str) -> str:
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ValueError("A runtime revision is a 40-character lowercase Git commit")
    return PUBLIC_ARCHIVE_URL.format(commit=commit)


def runtime_requirement(commit: str) -> str:
    """The one requirements.txt line that installs exactly ``commit``."""
    return f"{RUNTIME_DISTRIBUTION} @ {runtime_archive_url(commit)}"


def is_runtime_requirement_line(line: str) -> bool:
    """Whether a requirements.txt line installs the Mozaiks runtime distribution."""
    text = line.strip()
    if not text or text.startswith("#"):
        return False
    text = re.split(r"\s+#", text, maxsplit=1)[0].strip()
    if _EGG.search(text):
        return True
    location = text.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    if _WHEEL_NAME.fullmatch(re.split(r"[/\\]", location)[-1]):
        return True
    if text.startswith("-"):
        return False
    match = _NAME.fullmatch(text)
    if match is None:
        return False
    name, _extras, rest = match.groups()
    if re.sub(r"[-_.]+", "-", name).lower() != RUNTIME_DISTRIBUTION:
        return False
    return not rest or rest.startswith(_SPECIFIER_START)


def _record_entry(distribution: importlib.metadata.Distribution, name: str) -> Any | None:
    entries = [entry for entry in distribution.files or [] if str(entry).replace("\\", "/") == name]
    return entries[0] if len(entries) == 1 else None


def _same_path(first: Path, second: Path) -> bool:
    try:
        return os.path.normcase(str(first.resolve())) == os.path.normcase(str(second.resolve()))
    except OSError:
        return False


def _direct_url(distribution: importlib.metadata.Distribution) -> dict[str, Any]:
    raw = distribution.read_text("direct_url.json")
    if not raw:
        return {}
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("direct_url.json must be an object")
    return value


def read_installed_revision_file(distribution: importlib.metadata.Distribution, package_dir: Path) -> str:
    """Return the commit recorded in an installed distribution's verified revision file.

    The RECORD entry must exist with a sha256 hash, locate the file inside the
    imported ``package_dir`` and match its bytes. The file must carry the
    revision schema and an exact commit, and agree with any VCS install record.
    """
    entry = _record_entry(distribution, REVISION_FILE)
    if entry is None:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the installed distribution records no source revision")
    expected = package_dir / Path(REVISION_FILE).name
    digest = getattr(entry, "hash", None)
    try:
        located = Path(str(distribution.locate_file(entry)))
    except (OSError, ValueError) as exc:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file cannot be located") from exc
    if not _same_path(located, expected) or digest is None or getattr(digest, "mode", None) != "sha256":
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file is not part of the imported package")
    try:
        raw = expected.read_bytes()
    except OSError as exc:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file cannot be read") from exc
    actual = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
    if actual != digest.value:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file differs from its distribution")
    if len(raw) > _MAX_REVISION_BYTES:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file is too large")
    try:
        revision = json.loads(raw)
        direct = _direct_url(distribution)
        vcs = direct.get("vcs_info") or {}
        installed_commit = vcs.get("commit_id") if isinstance(vcs, dict) else None
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file is invalid") from exc
    commit = revision.get("commit") if isinstance(revision, dict) and revision.get("schema_version") == REVISION_SCHEMA else None
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file is invalid")
    if installed_commit and installed_commit != commit:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file differs from its VCS installation")
    return commit


def _bound_distribution(distribution: importlib.metadata.Distribution | None, package_dir: Path) -> bool:
    """Installed metadata describes the imported package only when RECORD locates it there."""
    if distribution is None:
        return False
    try:
        entry = _record_entry(distribution, "mozaiksai/__init__.py")
        if entry is None:
            return False
        return _same_path(Path(str(distribution.locate_file(entry))), package_dir / "__init__.py")
    except (OSError, ValueError):
        return False


def _installed_revision(distribution: importlib.metadata.Distribution, package_dir: Path) -> RuntimeRevision | None:
    if _record_entry(distribution, REVISION_FILE) is not None:
        return RuntimeRevision(read_installed_revision_file(distribution, package_dir), "installed_revision_file")
    try:
        url = _direct_url(distribution).get("url")
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the installation record is invalid") from exc
    match = _ARCHIVE_URL.fullmatch(url) if isinstance(url, str) else None
    return RuntimeRevision(match.group(1), "installed_archive_url") if match else None


def _git(root: Path, env: Mapping[str, str], *args: str) -> bytes:
    child_env = {key: value for key, value in env.items() if key not in _GIT_ENV_OVERRIDES}
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), *args],
            capture_output=True, check=False, timeout=_GIT_TIMEOUT_SECONDS, env=child_env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", f"git could not run: {type(exc).__name__}") from exc
    if result.returncode:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", f"git {args[0]} failed")
    return result.stdout


def _git_revision(root: Path, env: Mapping[str, str]) -> RuntimeRevision:
    if not (root / ".git").exists():
        raise RuntimeRevisionRefused(
            "RUNTIME_REVISION_UNKNOWN", "no verified installation metadata and no Git checkout",
        )
    toplevel = _git(root, env, "rev-parse", "--show-toplevel").decode("utf-8", "replace").strip()
    if not toplevel or not _same_path(Path(toplevel), root):
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the package is not at the root of its Git checkout")
    commit = _git(root, env, "rev-parse", "HEAD").decode("ascii", "replace").strip()
    if not _COMMIT.fullmatch(commit):
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the Git checkout has no exact commit")
    status = _git(
        root, env, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *RUNTIME_SOURCE_PATHS,
    )
    changed = [entry[3:] for entry in status.decode("utf-8", "replace").split("\0") if len(entry) > 3]
    if changed:
        shown = ", ".join(changed[:5]) + (" and more" if len(changed) > 5 else "")
        raise RuntimeRevisionRefused("RUNTIME_REVISION_DIRTY", f"uncommitted packaged changes: {shown}")
    return RuntimeRevision(commit, "git_checkout")


def _resolve_env_path(raw: str) -> Path:
    candidate = Path(raw).expanduser()
    return candidate if candidate.is_absolute() else Path.cwd() / candidate


def _check_same_root(root: Path, sibling_dirs: Mapping[str, Path | None], env: Mapping[str, str]) -> None:
    for name in ("factory_app", "mozaiks_cli"):
        located = sibling_dirs.get(name)
        if located is None or not _same_path(located, root / name):
            raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", f"{name} is imported from another location")
    for variable, expected in (
        ("MOZAIKS_FACTORY_APP_PATH", root / "factory_app"),
        ("MOZAIKS_WORKFLOWS_PATH", root / "factory_app" / "workflows"),
    ):
        raw = str(env.get(variable) or "").strip()
        if raw and not _same_path(_resolve_env_path(raw), expected):
            raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", f"{variable} points outside the running Mozaiks")


def resolve_runtime_revision(
    *,
    package_dir: Path,
    sibling_dirs: Mapping[str, Path | None],
    distribution: importlib.metadata.Distribution | None,
    env: Mapping[str, str],
) -> RuntimeRevision:
    """Return the exact commit of the Mozaiks code imported from ``package_dir``, or refuse."""
    root = package_dir.parent
    _check_same_root(root, sibling_dirs, env)
    if distribution is not None and _bound_distribution(distribution, package_dir):
        installed = _installed_revision(distribution, package_dir)
        if installed is not None:
            return installed
    return _git_revision(root, env)


def _import_dir(name: str) -> Path | None:
    module = sys.modules.get(name)
    if module is None:
        try:
            module = __import__(name)
        except ImportError:
            return None
    origin = getattr(module, "__file__", None)
    return Path(origin).resolve().parent if origin else None


def _resolve_process_revision() -> RuntimeRevision:
    package_dir = Path(__file__).resolve().parent
    try:
        distribution: importlib.metadata.Distribution | None = importlib.metadata.distribution(RUNTIME_DISTRIBUTION)
    except importlib.metadata.PackageNotFoundError:
        distribution = None
    return resolve_runtime_revision(
        package_dir=package_dir,
        sibling_dirs={name: _import_dir(name) for name in ("factory_app", "mozaiks_cli")},
        distribution=distribution,
        env=os.environ,
    )


_PROCESS_LOCK = threading.Lock()
_PROCESS_REVISION: RuntimeRevision | RuntimeRevisionRefused | None = None
_PUBLISHED: set[str] = set()


def capture_process_runtime_revision() -> RuntimeRevision | RuntimeRevisionRefused:
    """Record the commit this process started from; later calls return the first result."""
    global _PROCESS_REVISION
    with _PROCESS_LOCK:
        if _PROCESS_REVISION is None:
            try:
                _PROCESS_REVISION = _resolve_process_revision()
            except RuntimeRevisionRefused as refusal:
                _PROCESS_REVISION = refusal
        return _PROCESS_REVISION


def current_runtime_revision() -> RuntimeRevision:
    """The commit this process runs, refused when the checkout no longer matches its start."""
    started = capture_process_runtime_revision()
    current = _resolve_process_revision()
    if isinstance(started, RuntimeRevisionRefused) or started.commit != current.commit:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_DIRTY", "changed after Studio started; restart Studio")
    return current


async def _archive_status(url: str, *, transport: Any | None = None) -> int:
    import httpx

    async with httpx.AsyncClient(
        transport=transport, follow_redirects=True, timeout=_HTTP_TIMEOUT_SECONDS,
        headers={"User-Agent": "mozaiks-runtime-revision-check"},
    ) as client:
        response = await client.head(url)
    return response.status_code


async def verify_runtime_published(commit: str, *, transport: Any | None = None) -> None:
    """Confirm the public archive of ``commit`` can be fetched; read-only, cached when it can."""
    url = runtime_archive_url(commit)
    if commit in _PUBLISHED:
        return
    try:
        status = await _archive_status(url, transport=transport)
    except Exception as exc:  # any transport failure leaves publication unconfirmed
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNVERIFIED", f"archive check failed: {type(exc).__name__}") from exc
    if status == 200:
        _PUBLISHED.add(commit)
        return
    if status in (404, 410):
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNPUBLISHED", f"archive returned HTTP {status}")
    raise RuntimeRevisionRefused("RUNTIME_REVISION_UNVERIFIED", f"archive returned HTTP {status}")


__all__ = [
    "PUBLIC_ARCHIVE_URL",
    "REVISION_FILE",
    "REVISION_SCHEMA",
    "RUNTIME_REFUSAL_MESSAGES",
    "RUNTIME_SOURCE_PATHS",
    "RuntimeRevision",
    "RuntimeRevisionCode",
    "RuntimeRevisionRefused",
    "capture_process_runtime_revision",
    "current_runtime_revision",
    "is_runtime_requirement_line",
    "read_installed_revision_file",
    "resolve_runtime_revision",
    "runtime_archive_url",
    "runtime_requirement",
    "verify_runtime_published",
]
