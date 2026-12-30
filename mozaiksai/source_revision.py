"""The exact Mozaiks commit a generated app must install to run what built it.

An app built by Studio is validated against the Mozaiks runtime that Studio
runs. Its ``requirements.txt`` therefore pins that exact commit as a public
GitHub archive, not a version number that names whatever was published last.

Evidence for the running commit, in order:

1. installed distribution metadata, trusted only when its RECORD locates the
   imported ``mozaiksai`` package: the verified ``_build_revision.json`` that
   setup.py writes, then pip's ``direct_url.json`` for an archive install.
   Every installed file (Python sources, Factory YAML, pack templates, web
   shell and chat UI sources) must then match its RECORD hash, and no
   unlisted file may sit in the installed packages, apart from the mutable
   outputs named at their exact locations (``INSTALLED_MUTABLE_FILES``,
   ``INSTALLED_MUTABLE_DIRS``) and ``.pyc`` files in ``__pycache__`` folders;
2. a Git checkout whose packaged sources have no uncommitted, hidden or
   ignored change. Git runs without replacement objects and without any
   ``GIT_*`` variable of the calling environment.

Anything else is refused by name. The process records its commit at startup,
so an export never pins code the process is not running. A pin also requires
the app test image to record the same commit, so the app's checks ran on the
runtime it installs, and an export requires the commit to be on the main
branch of the public repository, not only fetchable through it.

This module imports only the standard library at load time (httpx and the
local Docker CLI arguments lazily), so ``setup.py``-adjacent tooling, the CLI
and the hosts can all use it. ``python -m mozaiksai.source_revision
--clean-head`` prints the commit of a clean checkout for image builds.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

REVISION_FILE = "mozaiksai/_build_revision.json"
REVISION_SCHEMA = "mozaiks.source_revision.v1"
PUBLIC_ARCHIVE_URL = "https://github.com/BlocUnited-LLC/mozaiks/archive/{commit}.zip"
# GitHub serves any commit of the fork network through the upstream archive
# URL, so fetchability alone does not make a commit Mozaiks code. A commit is
# published when it is reachable from the main branch: the comparison of the
# branch's head commit with it is "identical" or "behind". The head is read
# from the branches endpoint, which names only a branch; a short ref such as
# ``main`` in a comparison could also name a tag.
MAINLINE_BRANCH_URL = "https://api.github.com/repos/BlocUnited-LLC/mozaiks/branches/main"
MAINLINE_COMPARE_URL = "https://api.github.com/repos/BlocUnited-LLC/mozaiks/compare/{main}...{commit}"
RUNTIME_DISTRIBUTION = "mozaiks"
# The app test image (infra/docker/Dockerfile.preview) records the commit it was
# built from under this label.
VALIDATOR_IMAGE_REVISION_LABEL = "org.mozaiks.source-revision"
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
    # Read from the checkout root first by mozaiksai.core.usage.pricing.
    "ai-pricing/catalogs/usage-pricing.generated.json",
)
# What MANIFEST.in prunes from every distribution under those paths: tests and
# local outputs that no installed Mozaiks contains, so changing them changes
# no app's runtime.
RUNTIME_SOURCE_EXCLUDES = (
    "web_shell/node_modules",
    "web_shell/dist",
    "web_shell/.mozaiks-tailwind-sources",
    "web_shell/playwright",
    "web_shell/test-results",
    "web_shell/playwright-report",
)
# Untracked, ignored outputs that may sit under packaged paths but are never
# packaged code: caches, dependency and build trees, run logs and local env
# files. Any other ignored file there could be loaded and is not committed.
_OUTPUT_PARTS = frozenset({
    "__pycache__", "node_modules", "dist", "build", ".vite", "test-results", "playwright-report",
    "playwright-report-visual", ".mozaiks-tailwind-sources", "live-tail", ".pytest_cache",
    ".mypy_cache", ".ruff_cache",
})
_OUTPUT_SUFFIXES = (".pyc", ".pyo", ".log")
# What an installed Mozaiks rewrites or adds inside its own packages without
# changing what any app runs, each at its exact location. Every other file the
# distribution installed (Python sources, Factory workflow and build-context
# YAML, pack templates, the web shell and chat UI sources, catalogs) must match
# its RECORD hash, and no other file may be added to an installed package.
# The checkout's output rules above (``_is_output``) do not apply here: a
# directory name such as ``build`` or ``dist`` anywhere in a package would
# hide, for example, an added workflow under ``factory_app/workflows/build/``,
# which workflow discovery loads like any other.
# - ``web_shell/package-lock.json`` and ``web_shell/node_modules/``: the
#   Studio launcher's ``npm install`` in the installed web shell rewrites the
#   lockfile and adds the dependency tree (Vite keeps its caches inside it);
# - ``logs/logs/`` and ``logs/agent_outputs/``: run logs and agent outputs the
#   ``logs`` package writes beside itself by default;
# - ``.pyc`` files directly inside a ``__pycache__/`` folder of any package:
#   Python's bytecode cache, which it reads only for a source beside the
#   folder, and that source is verified. Any other file in such a folder, and
#   bytecode anywhere else (importable without a source), is refused.
# Generated apps (``MOZAIKS_GENERATED_ARTIFACTS_PATH``, default ``generated``)
# resolve beside the installed packages, never inside one, so they are never
# read.
INSTALLED_MUTABLE_FILES = frozenset({"web_shell/package-lock.json"})
INSTALLED_MUTABLE_DIRS = frozenset({"web_shell/node_modules", "logs/logs", "logs/agent_outputs"})
_BYTECODE_CACHE = "__pycache__"

RuntimeRevisionCode = Literal[
    "RUNTIME_REVISION_UNKNOWN",
    "RUNTIME_REVISION_DIRTY",
    "RUNTIME_REVISION_UNPUBLISHED",
    "RUNTIME_REVISION_UNVERIFIED",
    "RUNTIME_REVISION_MISMATCH",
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
        "The exact Mozaiks version this app needs is not part of the main Mozaiks code on GitHub. "
        "Merging a change there creates a new version instead of adding this one. Build the app "
        "again from a Studio that runs a version already on the main branch, or export it with the "
        "Mozaiks runtime included (mozaiks export with --vendor-runtime, from a Mozaiks checkout "
        "that has this version)."
    ),
    "RUNTIME_REVISION_UNVERIFIED": (
        "Mozaiks could not reach GitHub to confirm that the Mozaiks version this app needs is "
        "available. Check the connection, then try again in a minute."
    ),
    "RUNTIME_REVISION_MISMATCH": (
        "The app test image Studio checks apps in does not record the version of Mozaiks Studio "
        "runs, so a download could install code the app's checks never ran on. Restart Studio with "
        "the run-studio script so it rebuilds the test image from this checkout, or rebuild the "
        "test image you configured with the MOZAIKS_SOURCE_REVISION build argument, as the app "
        "validation guide shows, then build the app again."
    ),
}
# A refusal whose cause is known more precisely says so; its code is unchanged.
RUNTIME_REFUSAL_REASONS: dict[str, tuple[str, str]] = {
    "built_before_pinning": (
        "RUNTIME_REVISION_UNKNOWN",
        "This app was built before Studio recorded the exact version of Mozaiks it ran on. Build the "
        "app again to download it.",
    ),
    "no_revision_record": (
        "RUNTIME_REVISION_UNKNOWN",
        "This Studio cannot tell which exact version of Mozaiks it runs: it is not running from a Git "
        "checkout, and its installation recorded no version (for example, a container image built "
        "without MOZAIKS_SOURCE_REVISION). Run Studio from a Git checkout of Mozaiks, or rebuild its "
        "image with MOZAIKS_SOURCE_REVISION set, then build the app again.",
    ),
    "factory_elsewhere": (
        "RUNTIME_REVISION_UNKNOWN",
        "Studio uses Factory files from outside the Mozaiks it runs (MOZAIKS_FACTORY_APP_PATH, or an "
        "imported factory_app, points elsewhere), so the version that built this app is unclear. "
        "Clear that setting or run Studio from a single Mozaiks checkout, restart Studio, and build "
        "the app again.",
    ),
    "requirement_outside_index": (
        "RUNTIME_REVISION_UNKNOWN",
        "This app's requirements.txt installs a package from a link, a local path or another package "
        "index, so Mozaiks cannot confirm that the app installs only the Mozaiks version it was checked "
        "on. Change the app to use packages by name from the Python Package Index, then build it again.",
    ),
    "requirement_names_runtime_package": (
        "RUNTIME_REVISION_UNKNOWN",
        "This app's requirements.txt names a package that is part of Mozaiks itself, such as mozaiksai. "
        "Installing a package of that name from the Python Package Index could replace Mozaiks files, "
        "so Mozaiks cannot confirm that the app runs the version it was checked on. Remove that line, "
        "then build the app again.",
    ),
    "no_test_image": (
        "RUNTIME_REVISION_MISMATCH",
        "Studio had no app test image set up, so it cannot confirm that this app's checks ran on the "
        "version of Mozaiks a download would install, and the app cannot be downloaded. Start Docker, "
        "restart Studio with the run-studio script so it builds the test image (or give Studio a test "
        "image built as the app validation guide shows), and build the app again.",
    ),
    "github_error": (
        "RUNTIME_REVISION_UNVERIFIED",
        "GitHub answered but did not confirm that the Mozaiks version this app needs is available "
        "(it returned an error, for example a rate limit). Try again in a few minutes.",
    ),
}
_RETRYABLE = frozenset({"RUNTIME_REVISION_UNPUBLISHED", "RUNTIME_REVISION_UNVERIFIED"})

_COMMIT = re.compile(r"[0-9a-f]{40}")
_ARCHIVE_URL = re.compile(r"https://github\.com/BlocUnited-LLC/mozaiks/archive/([0-9a-f]{40})\.zip")
_MAX_REVISION_BYTES = 512
_GIT_TIMEOUT_SECONDS = 20
_HTTP_TIMEOUT_SECONDS = 10.0
# A refused publication check is answered from memory for this long, so a
# Launch page polling a rate-limited GitHub does not keep it rate limited.
_REFUSAL_CACHE_SECONDS = 60.0
# Git reads only the checkout: no replacement objects, no file-system monitor
# or untracked cache that could report a stale state, and (in _git_env) no
# GIT_* variable that could select another repository, index, object store or
# configuration.
_GIT_OPTIONS = (
    "--no-optional-locks", "--no-replace-objects",
    "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
)
_NAME =re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(\[[^\]]*\])?\s*(.*)")
_SPECIFIER_START = ("==", "!=", "<=", ">=", "~=", "<", ">", "@", ";", "(")
_EGG = re.compile(r"#egg=mozaiks(?=$|[\[&\s])", re.IGNORECASE)
_WHEEL_NAME = re.compile(r"mozaiks-[^-/\\\s]+-[^/\\\s]+\.whl", re.IGNORECASE)
# Optional extras such as ``[azure]``: they add dependencies, not other runtime code.
RUNTIME_EXTRAS_PATTERN = r"\[\s*[A-Za-z0-9][A-Za-z0-9._-]*(?:\s*,\s*[A-Za-z0-9][A-Za-z0-9._-]*)*\s*\]"
_EXTRA_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# Every local archive pip installs from a bare name (pip's ARCHIVE_EXTENSIONS).
_ARCHIVE_SUFFIXES = (
    ".whl", ".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tar.xz", ".txz", ".tlz", ".tar.lz", ".tar.lzma",
)
# The import packages a Mozaiks installation provides besides the ``mozaiks``
# distribution's own name (setup.py PACKAGE_INCLUDES and the chat-ui
# package_dir), as normalized distribution names. pip lets one distribution
# overwrite another's files, so a requirement of one of these names could
# replace Mozaiks code even when it comes from the package index.
RUNTIME_PACKAGE_NAMES = frozenset({"mozaiksai", "mozaiks-cli", "factory-app", "mozaiks-chat-ui", "web-shell", "logs"})
_LINE_HASHES = re.compile(r"(?:\s+--hash[=\s]\S+)+$")
# A bundle whose build could not pin a runtime says so in requirements.txt, so
# whoever opens the folder, and every export path, reads the same refusal.
UNPINNED_RUNTIME_PREFIX = "# Mozaiks runtime not pinned: "
_UNPINNED_RUNTIME_LINE = re.compile(
    re.escape(UNPINNED_RUNTIME_PREFIX) + r"(RUNTIME_REVISION_[A-Z]+)(?: \(([a-z_]+)\))?\..*"
)


class RuntimeRevisionRefused(Exception):
    """The running Mozaiks commit cannot be pinned or fetched; ``code`` names why."""

    def __init__(self, code: str, detail: str = "", *, reason: str | None = None) -> None:
        if code not in RUNTIME_REFUSAL_MESSAGES:
            raise ValueError(f"Unknown runtime revision refusal: {code}")
        if reason is not None and RUNTIME_REFUSAL_REASONS.get(reason, ("",))[0] != code:
            raise ValueError(f"Unknown {code} reason: {reason}")
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.reason = reason

    @property
    def message(self) -> str:
        """Plain words for people, naming the cause when it is known; never a local path."""
        if self.reason is not None:
            return RUNTIME_REFUSAL_REASONS[self.reason][1]
        return RUNTIME_REFUSAL_MESSAGES[self.code]

    def record(self) -> dict[str, str]:
        """The stored form of this refusal, read back by :meth:`from_record`."""
        stored = {"status": "refused", "code": self.code, "detail": self.detail}
        if self.reason is not None:
            stored["reason"] = self.reason
        return stored

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> RuntimeRevisionRefused:
        reason = record.get("reason")
        try:
            return cls(
                str(record.get("code") or ""), str(record.get("detail") or ""),
                reason=reason if isinstance(reason, str) else None,
            )
        except ValueError:
            return cls("RUNTIME_REVISION_UNKNOWN", "the build recorded an unknown refusal")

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


def runtime_requirement(commit: str, extras: Iterable[str] = ()) -> str:
    """The one requirements.txt line that installs exactly ``commit``, with optional extras."""
    names = sorted({extra.lower() for extra in extras})
    if any(not _EXTRA_NAME.fullmatch(name) for name in names):
        raise ValueError("A runtime extra is a package extra name such as azure")
    marker = f"[{','.join(names)}]" if names else ""
    return f"{RUNTIME_DISTRIBUTION}{marker} @ {runtime_archive_url(commit)}"


def runtime_requirement_extras(line: str) -> list[str]:
    """The extras, such as ``azure``, a Mozaiks runtime requirement line asks for."""
    if not is_runtime_requirement_line(line):
        return []
    text = re.split(r"\s+#", line.strip(), maxsplit=1)[0].strip()
    egg = re.search(r"#egg=mozaiks(\[[^\]]*\])", text, re.IGNORECASE)
    trailing = re.search(rf"({RUNTIME_EXTRAS_PATTERN})$", text.split("#", 1)[0].split("?", 1)[0])
    named = _NAME.fullmatch(text)
    found = egg.group(1) if egg else trailing.group(1) if trailing else named.group(2) if named else None
    names = (found or "[]")[1:-1].split(",")
    return sorted({name.strip().lower() for name in names if _EXTRA_NAME.fullmatch(name.strip())})


def is_index_requirement_line(line: str) -> bool:
    """Whether a requirements.txt line installs nothing, or a package by name from the package index.

    Links, VCS and local paths, archives, editable installs and any option
    line (``-r``, ``-c``, ``--index-url`` and so on) are not index lines.
    """
    text = line.strip()
    if not text or text.startswith("#"):
        return True
    text = _LINE_HASHES.sub("", re.split(r"\s+#", text, maxsplit=1)[0].strip())
    if text.startswith("-") or any(mark in text for mark in ("://", "/", "\\")):
        return False
    match = _NAME.fullmatch(text)
    if match is None or match.group(1).lower().endswith(_ARCHIVE_SUFFIXES):
        return False
    rest = match.group(3).strip()
    return not rest or (rest.startswith(_SPECIFIER_START) and not rest.startswith("@"))


def is_runtime_package_requirement_line(line: str) -> bool:
    """Whether a requirements.txt line names a package that is part of Mozaiks itself, such as ``mozaiksai``.

    The ``mozaiks`` distribution is the runtime line (:func:`is_runtime_requirement_line`).
    """
    text = re.split(r"\s+#", line.strip(), maxsplit=1)[0].strip()
    if not text or text.startswith(("#", "-")):
        return False
    match = _NAME.fullmatch(text)
    return match is not None and re.sub(r"[-_.]+", "-", match.group(1)).lower() in RUNTIME_PACKAGE_NAMES


def unpinned_runtime_comment(refusal: RuntimeRevisionRefused) -> str:
    """The requirements.txt comment that records why a build installs no Mozaiks runtime."""
    cause = refusal.code + (f" ({refusal.reason})" if refusal.reason else "")
    return (
        f"{UNPINNED_RUNTIME_PREFIX}{cause}. This folder installs no Mozaiks runtime and cannot run as "
        "is; the app's Launch page in Studio says why."
    )


def recorded_runtime_refusal(requirements: str) -> RuntimeRevisionRefused | None:
    """The refusal a build recorded in its requirements.txt, if it recorded one."""
    for line in requirements.splitlines():
        match = _UNPINNED_RUNTIME_LINE.fullmatch(line.strip())
        if match:
            return RuntimeRevisionRefused.from_record({
                "code": match.group(1), "detail": "the build recorded that it could not pin a runtime",
                "reason": match.group(2),
            })
    return None


def pinned_runtime_extras(line: str, commit: str) -> str | None:
    """The extras (``""`` when none) of a line installing exactly the archive of ``commit``, else ``None``."""
    match = re.fullmatch(
        rf"(?i:{RUNTIME_DISTRIBUTION})\s*({RUNTIME_EXTRAS_PATTERN})?\s*@\s*{re.escape(runtime_archive_url(commit))}",
        line.strip(),
    )
    return (match.group(1) or "") if match else None


def is_runtime_requirement_line(line: str) -> bool:
    """Whether a requirements.txt line installs the Mozaiks runtime distribution."""
    text = line.strip()
    if not text or text.startswith("#"):
        return False
    text = re.split(r"\s+#", text, maxsplit=1)[0].strip()
    if _EGG.search(text):
        return True
    location = re.sub(rf"{RUNTIME_EXTRAS_PATTERN}$", "", text.split("#", 1)[0].split("?", 1)[0]).rstrip("/")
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
    revision schema and an exact commit, and agree with any VCS install record
    and with the canonical archive URL pip recorded for the install.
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
        url = direct.get("url")
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file is invalid") from exc
    commit = revision.get("commit") if isinstance(revision, dict) and revision.get("schema_version") == REVISION_SCHEMA else None
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file is invalid")
    if installed_commit and installed_commit != commit:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file differs from its VCS installation")
    archive = _ARCHIVE_URL.fullmatch(url) if isinstance(url, str) else None
    if archive is not None and archive.group(1) != commit:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the revision file differs from the archive it was installed from")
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


def _verify_installed_sources(distribution: importlib.metadata.Distribution) -> None:
    """The installed Mozaiks files are exactly the ones the distribution's RECORD lists.

    Each listed file must match its sha256: Python sources, and also the
    packaged assets that decide what a build produces and runs, such as
    Factory workflow YAML, pack templates and the shipped web shell and chat
    UI sources. No unlisted file may sit in a package the distribution
    installed. Only the exact locations in ``INSTALLED_MUTABLE_FILES`` and
    ``INSTALLED_MUTABLE_DIRS``, and ``.pyc`` files in ``__pycache__``
    folders, are exempt; the checkout's directory-name output rules
    (:func:`_is_output`) do not apply inside an installed package.
    """
    # RECORD itself, not ``distribution.files``, which leaves out deleted files.
    try:
        rows = list(csv.reader((distribution.read_text("RECORD") or "").splitlines()))
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the installation record cannot be read") from exc
    listed: set[str] = set()
    package_roots: dict[str, Path] = {}
    changed: list[str] = []
    for row in rows:
        name = row[0].replace("\\", "/") if row else ""
        top = name.split("/", 1)[0]
        if "/" not in name or top in ("", "..") or top.endswith((".dist-info", ".data")):
            continue
        if _BYTECODE_CACHE in name.split("/")[:-1]:
            continue  # pip lists the bytecode it compiled without a hash.
        mode, _, expected = (row[1] if len(row) > 1 else "").partition("=")
        try:
            located = Path(str(distribution.locate_file(name))).resolve()
        except (OSError, ValueError) as exc:
            raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "an installed file cannot be located") from exc
        listed.add(os.path.normcase(str(located)))
        package_roots.setdefault(top, located.parents[len(name.split("/")) - 2])
        if name in INSTALLED_MUTABLE_FILES:
            continue
        if mode != "sha256" or not expected:
            raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", f"the installation record does not hash {name}")
        try:
            raw = located.read_bytes()
        except OSError:
            changed.append(name)
            continue
        if base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=") != expected:
            changed.append(name)
    for directory in sorted(package_roots.values()):
        for folder, folders, names in os.walk(directory):
            relative = Path(folder).relative_to(directory.parent).as_posix()
            # Only the exact mutable locations are skipped, never a directory
            # name wherever it appears (see INSTALLED_MUTABLE_DIRS).
            folders[:] = [item for item in folders if f"{relative}/{item}" not in INSTALLED_MUTABLE_DIRS]
            in_cache = Path(folder).name == _BYTECODE_CACHE
            changed.extend(
                f"{relative}/{item}" for item in names
                if f"{relative}/{item}" not in INSTALLED_MUTABLE_FILES
                and not (in_cache and item.endswith(".pyc"))
                and os.path.normcase(str(Path(folder, item).resolve())) not in listed
            )
    if changed:
        shown = ", ".join(sorted(changed)[:5]) + (" and more" if len(changed) > 5 else "")
        raise RuntimeRevisionRefused(
            "RUNTIME_REVISION_DIRTY", f"installed Mozaiks files differ from their distribution: {shown}",
        )


def _git_env(env: Mapping[str, str]) -> dict[str, str]:
    """``env`` without any ``GIT_*`` variable, so only the checkout's own state decides."""
    return {key: value for key, value in env.items() if not key.upper().startswith("GIT_")}


def _pathspec() -> tuple[str, ...]:
    """The packaged paths, less what MANIFEST.in prunes from every distribution."""
    return (*RUNTIME_SOURCE_PATHS, *(f":(exclude){path}" for path in RUNTIME_SOURCE_EXCLUDES))


def _git(root: Path, env: Mapping[str, str], *args: str) -> bytes:
    try:
        result = subprocess.run(
            ["git", *_GIT_OPTIONS, "-C", str(root), *args],
            capture_output=True, check=False, timeout=_GIT_TIMEOUT_SECONDS, env=_git_env(env),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", f"git could not run: {type(exc).__name__}") from exc
    if result.returncode:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", f"git {args[0]} failed")
    return result.stdout


def _is_output(path: str) -> bool:
    parts = path.rstrip("/").split("/")
    if parts[:2] == ["logs", "logs"]:
        return True
    if any(part in _OUTPUT_PARTS or part.endswith(".egg-info") for part in parts):
        return True
    name = parts[-1]
    return name == ".env" or name.startswith(".env.") or name.endswith(_OUTPUT_SUFFIXES)


def _ignored_sources(root: Path, env: Mapping[str, str]) -> list[str]:
    """Ignored files under the packaged paths that are not known build, cache or run outputs."""
    listed = _git(
        root, env, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory",
        "--", *_pathspec(),
    ).decode("utf-8", "replace").split("\0")
    found: list[str] = []
    for entry in filter(None, listed):
        if _is_output(entry):
            continue
        if not entry.endswith("/"):
            found.append(entry)
            continue
        # A wholly ignored directory: look inside it, skipping output trees.
        for directory, folders, names in os.walk(root / entry):
            relative = Path(directory).relative_to(root).as_posix()
            folders[:] = [name for name in folders if not _is_output(f"{relative}/{name}")]
            found.extend(f"{relative}/{name}" for name in names if not _is_output(f"{relative}/{name}"))
    return found


def _hidden_index_entries(root: Path, env: Mapping[str, str]) -> list[str]:
    """Packaged files whose changes git status would not report (assume-unchanged or skip-worktree)."""
    listed = _git(root, env, "ls-files", "-z", "-v", "--", *_pathspec()).decode("utf-8", "replace")
    return [entry[2:] for entry in listed.split("\0") if len(entry) > 2 and (entry[0].islower() or entry[0] == "S")]


def _git_revision(root: Path, env: Mapping[str, str]) -> RuntimeRevision:
    if not (root / ".git").exists():
        raise RuntimeRevisionRefused(
            "RUNTIME_REVISION_UNKNOWN", "no verified installation metadata and no Git checkout",
            reason="no_revision_record",
        )
    toplevel = _git(root, env, "rev-parse", "--show-toplevel").decode("utf-8", "replace").strip()
    if not toplevel or not _same_path(Path(toplevel), root):
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the package is not at the root of its Git checkout")
    commit = _git(root, env, "rev-parse", "HEAD").decode("ascii", "replace").strip()
    if not _COMMIT.fullmatch(commit):
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the Git checkout has no exact commit")
    status = _git(
        root, env, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *_pathspec(),
    )
    changed = [entry[3:] for entry in status.decode("utf-8", "replace").split("\0") if len(entry) > 3]
    for kind, paths in (
        ("uncommitted packaged changes", changed),
        ("packaged files hidden from git status", _hidden_index_entries(root, env)),
        ("ignored files under packaged paths", _ignored_sources(root, env)),
    ):
        if paths:
            shown = ", ".join(paths[:5]) + (" and more" if len(paths) > 5 else "")
            raise RuntimeRevisionRefused("RUNTIME_REVISION_DIRTY", f"{kind}: {shown}")
    return RuntimeRevision(commit, "git_checkout")


def _resolve_env_path(raw: str) -> Path:
    candidate = Path(raw).expanduser()
    return candidate if candidate.is_absolute() else Path.cwd() / candidate


def _check_same_root(root: Path, sibling_dirs: Mapping[str, Path | None], env: Mapping[str, str]) -> None:
    """The generator code and its packs come from the pinned root.

    ``MOZAIKS_WORKFLOWS_PATH`` is not checked: a product host binds its own
    workflows root there, and the AppGenerator code that writes the pin is the
    imported ``factory_app`` checked here.
    """
    for name in ("factory_app", "mozaiks_cli"):
        located = sibling_dirs.get(name)
        if located is None or not _same_path(located, root / name):
            raise RuntimeRevisionRefused(
                "RUNTIME_REVISION_UNKNOWN", f"{name} is imported from another location", reason="factory_elsewhere",
            )
    raw = str(env.get("MOZAIKS_FACTORY_APP_PATH") or "").strip()
    if raw and not _same_path(_resolve_env_path(raw), root / "factory_app"):
        raise RuntimeRevisionRefused(
            "RUNTIME_REVISION_UNKNOWN", "MOZAIKS_FACTORY_APP_PATH points outside the running Mozaiks",
            reason="factory_elsewhere",
        )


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
            _verify_installed_sources(distribution)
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
_REFUSED_CHECKS: dict[str, tuple[float, RuntimeRevisionRefused]] = {}
_clock = time.monotonic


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


class _MainBranchUnreadable(Exception):
    """GitHub did not name the head commit of the main branch."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


def _json_object(response: Any) -> dict[str, Any] | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


async def _mainline_status(commit: str, *, transport: Any | None = None) -> tuple[int, str | None]:
    """GitHub's HTTP status for comparing the main branch's head with ``commit``, and the comparison status.

    Two requests: the branches endpoint names the head commit of the branch
    ``main`` (never a tag of that name), and the comparison is between two
    exact commits. Raises :class:`_MainBranchUnreadable` when the first
    request does not name that head.
    """
    import httpx

    async with httpx.AsyncClient(
        transport=transport, follow_redirects=True, timeout=_HTTP_TIMEOUT_SECONDS,
        headers={
            "User-Agent": "mozaiks-runtime-revision-check",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    ) as client:
        branch = await client.get(MAINLINE_BRANCH_URL)
        body = _json_object(branch) if branch.status_code == 200 else None
        head = body.get("commit") if body is not None and body.get("name") == "main" else None
        main = head.get("sha") if isinstance(head, dict) else None
        if not isinstance(main, str) or not _COMMIT.fullmatch(main):
            raise _MainBranchUnreadable(branch.status_code)
        response = await client.get(MAINLINE_COMPARE_URL.format(main=main, commit=commit), params={"per_page": "1"})
    comparison: str | None = None
    if response.status_code == 200:
        value = (_json_object(response) or {}).get("status")
        comparison = value if isinstance(value, str) else None
    return response.status_code, comparison


async def verify_runtime_published(commit: str, *, transport: Any | None = None) -> None:
    """Confirm ``commit`` is on the main branch of the public repository; read-only, cached when it is.

    Two anonymous GitHub API requests (the anonymous limit is 60 an hour): a
    commit on main is remembered for the life of the process, and a refusal
    for a minute, so repeated checks do not keep calling GitHub. A commit on
    main is always served by its public archive URL; a commit only in a fork,
    or on a branch that never merged, is refused even though GitHub would
    serve its archive.
    """
    runtime_archive_url(commit)  # refuses anything but an exact commit
    if commit in _PUBLISHED:
        return
    cached = _REFUSED_CHECKS.get(commit)
    if cached is not None and _clock() - cached[0] < _REFUSAL_CACHE_SECONDS:
        raise RuntimeRevisionRefused(cached[1].code, cached[1].detail, reason=cached[1].reason)
    refusal = await _mainline_refusal(commit, transport=transport)
    if refusal is None:
        _PUBLISHED.add(commit)
        _REFUSED_CHECKS.pop(commit, None)
        return
    _REFUSED_CHECKS[commit] = (_clock(), refusal)
    raise refusal


async def _mainline_refusal(commit: str, *, transport: Any | None) -> RuntimeRevisionRefused | None:
    """Why ``commit`` is not confirmed to be on main, or ``None`` when it is."""
    try:
        status, comparison = await _mainline_status(commit, transport=transport)
    except _MainBranchUnreadable as exc:
        return RuntimeRevisionRefused(
            "RUNTIME_REVISION_UNVERIFIED", f"GitHub did not name the head of the main branch (HTTP {exc.status})",
            reason="github_error",
        )
    except Exception as exc:  # any transport failure leaves publication unconfirmed
        refusal = RuntimeRevisionRefused("RUNTIME_REVISION_UNVERIFIED", f"GitHub check failed: {type(exc).__name__}")
        refusal.__cause__ = exc
        return refusal
    if status == 200 and comparison in ("identical", "behind"):
        return None
    if status == 200 and comparison in ("ahead", "diverged"):
        return RuntimeRevisionRefused("RUNTIME_REVISION_UNPUBLISHED", f"the commit is not on main (comparison {comparison})")
    if status in (404, 410, 422):
        return RuntimeRevisionRefused("RUNTIME_REVISION_UNPUBLISHED", f"GitHub does not have the commit (HTTP {status})")
    return RuntimeRevisionRefused(
        "RUNTIME_REVISION_UNVERIFIED", f"GitHub returned HTTP {status} ({comparison or 'no comparison'})",
        reason="github_error",
    )


def image_runtime_revision(image_id: str | None) -> str | None:
    """The Mozaiks commit a local Docker image records in its revision label, or ``None``."""
    if not image_id:
        return None
    from mozaiksai.core.adapters.local_docker_cli import _docker_cli_env, _docker_prefix

    template = "{{.Id}} {{index .Config.Labels \"" + VALIDATOR_IMAGE_REVISION_LABEL + "\"}}"
    with tempfile.TemporaryDirectory(prefix="mozaiks-docker-cli-") as config_dir:
        try:
            result = subprocess.run(
                [*_docker_prefix(config_dir), "image", "inspect", "--format", template, image_id],
                capture_output=True, text=True, timeout=_GIT_TIMEOUT_SECONDS, check=False, env=_docker_cli_env(),
            )
        except (OSError, subprocess.SubprocessError):
            return None
    found, _, label = result.stdout.strip().partition(" ")
    if result.returncode or found != image_id or not _COMMIT.fullmatch(label):
        return None
    return label


def require_validator_runtime(commit: str, image_id: str | None) -> None:
    """Refuse unless the app test image ``image_id`` records exactly ``commit``.

    Generated apps are checked only inside that image, so this binds the pin
    to the runtime the checks ran on.
    """
    recorded = image_runtime_revision(image_id)  # None when no image is configured
    if recorded == commit:
        return
    if not image_id:
        raise RuntimeRevisionRefused(
            "RUNTIME_REVISION_MISMATCH", f"no app test image is configured; Studio runs {commit}", reason="no_test_image",
        )
    found = f"the app test image records {recorded}" if recorded else "the app test image records no Mozaiks commit"
    raise RuntimeRevisionRefused("RUNTIME_REVISION_MISMATCH", f"{found}; Studio runs {commit}")


def clean_checkout_commit(root: Path, env: Mapping[str, str] | None = None) -> str:
    """The ``HEAD`` of the Git checkout at ``root``, refused unless its packaged paths are clean.

    The check Studio applies before it pins an app: no packaged file has an
    uncommitted change, a change hidden from git status or an ignored file
    that is not a known output, and Git runs without replacement objects or
    the ``GIT_*`` variables of ``env``. setup.py uses it before it records a
    distribution's revision, and ``--clean-head`` before an image is labelled.
    """
    return _git_revision(root, os.environ if env is None else env).commit


def main(argv: list[str] | None = None) -> int:
    """``--clean-head [--root DIR]``: print HEAD only when the checkout's packaged paths are clean."""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m mozaiksai.source_revision")
    parser.add_argument("--clean-head", action="store_true", required=True,
                        help="print the HEAD commit when no packaged file is changed, hidden or ignored")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent,
                        help="the Mozaiks checkout (default: the one this module is imported from)")
    arguments = parser.parse_args(argv)
    try:
        commit = clean_checkout_commit(arguments.root.resolve())
    except RuntimeRevisionRefused as refusal:
        print(f"{refusal.code}: {refusal.detail}", file=sys.stderr)
        return 1
    print(commit)
    return 0


__all__ = [
    "MAINLINE_BRANCH_URL",
    "MAINLINE_COMPARE_URL",
    "PUBLIC_ARCHIVE_URL",
    "REVISION_FILE",
    "REVISION_SCHEMA",
    "RUNTIME_EXTRAS_PATTERN",
    "RUNTIME_PACKAGE_NAMES",
    "RUNTIME_REFUSAL_MESSAGES",
    "RUNTIME_REFUSAL_REASONS",
    "RUNTIME_SOURCE_EXCLUDES",
    "RUNTIME_SOURCE_PATHS",
    "UNPINNED_RUNTIME_PREFIX",
    "VALIDATOR_IMAGE_REVISION_LABEL",
    "RuntimeRevision",
    "RuntimeRevisionCode",
    "RuntimeRevisionRefused",
    "capture_process_runtime_revision",
    "clean_checkout_commit",
    "current_runtime_revision",
    "image_runtime_revision",
    "is_index_requirement_line",
    "is_runtime_package_requirement_line",
    "is_runtime_requirement_line",
    "pinned_runtime_extras",
    "read_installed_revision_file",
    "recorded_runtime_refusal",
    "require_validator_runtime",
    "resolve_runtime_revision",
    "runtime_archive_url",
    "runtime_requirement",
    "runtime_requirement_extras",
    "unpinned_runtime_comment",
    "verify_runtime_published",
]


if __name__ == "__main__":
    raise SystemExit(main())
