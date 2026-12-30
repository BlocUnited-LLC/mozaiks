"""Export a generated app bundle with the exact Mozaiks runtime that built it.

A Studio build records its runtime in provenance.yaml and pins it in
requirements.txt as the public GitHub archive of that commit. ``mozaiks export``
checks that commit is on the main branch of the public Mozaiks repository and
copies the bundle, leaving out local files a run adds beside it. With
``--vendor-runtime`` it instead builds a wheel from that commit in the local
Mozaiks checkout and ships it inside the bundle, for a commit that is not
published. Nothing is pushed or published.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

_TEXT_FILES = ("provenance.yaml", "requirements.txt")
# What running or developing an app leaves beside it, never part of a build:
# `mozaiks serve` creates .env with real keys, Python and Node write caches and
# environments. Studio's ZIP never contains them.
_LOCAL_DIRS = frozenset({"__pycache__", "node_modules", ".venv", "venv", ".git", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
# What a served app stores in its working directory (the bundle, when it is
# served from there as documented): logs, chat uploads (UPLOAD_STORAGE_DIR),
# generated media (MOZAIKS_MEDIA_STORAGE_DIR) and locally stored artifact
# bundles. These hold other people's files.
_LOCAL_TOP_DIRS = frozenset({"logs", "uploads", "generated_media", "generated_artifacts"})
# Settings that move a served app's stored files elsewhere; a folder they name
# inside the bundle is left out too.
_DATA_DIR_SETTINGS = ("UPLOAD_STORAGE_DIR", "MOZAIKS_MEDIA_STORAGE_DIR")


class ExportError(Exception):
    """The bundle cannot be exported as asked; the message says why in plain words."""


def _is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _is_local_file(name: str) -> bool:
    secret = (name == ".env" or name.startswith(".env.")) and not name.endswith(".example")
    return secret or name.endswith((".pyc", ".pyo"))


def _key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _configured_data_dirs(bundle: Path) -> set[str]:
    """Data folders that a served app's settings place inside ``bundle``.

    Each setting is read as ``mozaiks serve`` sees it: this process's
    environment first, then the bundle's own ``.env``. A relative value is
    taken relative to the bundle, where the app is served from.
    """
    values = {name: os.environ.get(name, "") for name in _DATA_DIR_SETTINGS}
    env_file = bundle / ".env"
    disabled = os.getenv("PYTHON_DOTENV_DISABLED", "").strip().lower() in {"1", "true", "yes"}
    if not disabled and env_file.is_file() and not all(value.strip() for value in values.values()):
        from dotenv import dotenv_values

        stored = dotenv_values(env_file)
        values = {name: value or str(stored.get(name) or "") for name, value in values.items()}
    found: set[str] = set()
    for name, value in values.items():
        if not value.strip():
            continue
        candidate = Path(value.strip()).expanduser()
        resolved = (candidate if candidate.is_absolute() else bundle / candidate).resolve()
        if _key(resolved) == _key(bundle):
            raise ExportError(
                f"{name} names the app folder itself, so the files people stored cannot be told apart "
                "from the app's own files. Point it at another folder, then export again."
            )
        if resolved.is_relative_to(bundle):
            found.add(_key(resolved))
    return found


def _bundle_files(bundle: Path) -> tuple[list[str], list[str]]:
    """The app's files, and the local files and folders left out (folders end with ``/``)."""
    if not (bundle / "app.json").is_file():
        raise ExportError(f"{bundle} is not an app bundle root: it has no app.json")
    data_dirs = _configured_data_dirs(bundle)
    files: list[str] = []
    skipped: list[str] = []
    for directory, folders, names in os.walk(bundle):
        relative = Path(directory).relative_to(bundle)
        local = {
            name for name in folders
            if name in _LOCAL_DIRS or (name in _LOCAL_TOP_DIRS and relative == Path("."))
            or _key(Path(directory) / name) in data_dirs
        }
        skipped.extend(f"{(relative / name).as_posix()}/" for name in sorted(local))
        folders[:] = [name for name in folders if name not in local]
        skipped.extend((relative / name).as_posix() for name in names if _is_local_file(name))
        names = [name for name in names if not _is_local_file(name)]
        for name in [*folders, *names]:
            if _is_link(Path(directory) / name):
                raise ExportError(f"Links are not exported: {(relative / name).as_posix()}")
        files.extend((relative / name).as_posix() for name in names)
    return sorted(files), sorted(skipped)


def _runtime_files(bundle: Path, names: list[str]) -> dict[str, str | bytes]:
    files: dict[str, str | bytes] = {
        name: (bundle / name).read_text(encoding="utf-8") for name in _TEXT_FILES if name in names
    }
    # A vendored wheel is checked by presence only; its bytes are not needed here.
    files.update({name: b"" for name in names if name.startswith("vendor/")})
    return files


def _check_output(output: Path) -> None:
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ExportError(f"{output} must be a new or empty directory")


def _copy_bundle(bundle: Path, names: list[str], output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    for name in names:
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(bundle / name, target)


def _runtime_checkout() -> Path:
    """The Mozaiks checkout this CLI runs from (an installed package is not one)."""
    import mozaiksai

    return Path(mozaiksai.__file__).resolve().parent.parent


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    # The commit's own tree: no GIT_* variable and no replacement object can substitute another.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-c", "core.autocrlf=false", "-c", "core.eol=lf", "-C", str(repo), *args],
            capture_output=True, check=False, timeout=600, env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        from mozaiksai.source_revision import RuntimeRevisionRefused

        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "git could not run") from exc
    if check and result.returncode:
        raise ExportError(f"git {args[0]} failed: {result.stderr.decode('utf-8', 'replace').strip()}")
    return result


def _build_requirements(source: Path) -> list[str]:
    """The ``[build-system] requires`` of the archived commit, exactly as it declares them."""
    import tomllib

    try:
        declared = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["build-system"]["requires"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [str(item) for item in declared] if isinstance(declared, list) else []


def _build_runtime_wheel(repo: Path, revision: str, workdir: Path) -> Path:
    """Build a wheel from exactly ``revision`` in ``repo``, carrying its revision file."""
    from mozaiksai.source_revision import REVISION_FILE, REVISION_SCHEMA, RuntimeRevisionRefused

    if not (repo / ".git").exists():
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the running Mozaiks is not a Git checkout")
    if _git(repo, "cat-file", "-e", f"{revision}^{{commit}}", check=False).returncode:
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the local Mozaiks checkout does not contain the revision")
    source = workdir / "source"
    source.mkdir()
    archive = workdir / "source.tar"
    _git(repo, "archive", "--format=tar", f"--output={archive}", revision)
    with tarfile.open(archive) as tar:
        tar.extractall(source, filter="data")
    # The same bytes setup.py writes, so the wheel records the exact commit.
    (source / REVISION_FILE).write_bytes((json.dumps(
        {"schema_version": REVISION_SCHEMA, "commit": revision}, sort_keys=True, separators=(",", ":"),
    ) + "\n").encode("utf-8"))
    wheels = workdir / "wheels"
    built = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "--check-build-dependencies",
         "--disable-pip-version-check", "--wheel-dir", str(wheels), str(source)],
        capture_output=True, text=True, check=False, cwd=workdir,
        env={**os.environ, "PYTHON_DOTENV_DISABLED": "1"},
    )
    if built.returncode:
        tail = "\n".join((built.stdout + built.stderr).strip().splitlines()[-15:])
        requires = _build_requirements(source)
        install = " ".join(f'"{requirement}"' for requirement in requires) or '"setuptools" "wheel"'
        raise ExportError(
            "Building the Mozaiks runtime wheel failed. The build runs in this Python environment and needs "
            f"the build requirements of that Mozaiks commit ({', '.join(requires) or 'setuptools, wheel'}). "
            f'Install them with: "{sys.executable}" -m pip install {install}\n'
            f"then run this command again. pip reported:\n{tail}"
        )
    found = sorted(wheels.glob("mozaiks-*.whl"))
    if len(found) != 1:
        raise ExportError("Building the Mozaiks runtime did not produce exactly one wheel")
    with zipfile.ZipFile(found[0]) as wheel:
        try:
            recorded = json.loads(wheel.read(REVISION_FILE))
        except (KeyError, ValueError) as exc:
            raise ExportError("The built runtime wheel does not record its source revision") from exc
    if recorded != {"schema_version": REVISION_SCHEMA, "commit": revision}:
        raise ExportError("The built runtime wheel records a different source revision")
    return found[0]


def _vendor_bundle(output: Path, wheel: Path, revision: str) -> None:
    from factory_app.workflows.AppGenerator.tools.deployment_contract import (
        vendored_runtime_dockerfile,
    )
    from mozaiksai.core.runtime.app.provenance import (
        AppProvenanceRuntime,
        set_app_provenance_runtime,
    )
    from mozaiksai.source_revision import is_runtime_requirement_line, pinned_runtime_extras

    (output / "vendor").mkdir(exist_ok=True)
    shutil.copyfile(wheel, output / "vendor" / wheel.name)
    requirements = output / "requirements.txt"
    lines = requirements.read_text(encoding="utf-8").splitlines()
    runtime_lines = [index for index, line in enumerate(lines) if is_runtime_requirement_line(line)]
    # Extras such as [azure] on the pinned line stay on the wheel line.
    extras = pinned_runtime_extras(lines[runtime_lines[0]], revision) if len(runtime_lines) == 1 else None
    vendored = f"./vendor/{wheel.name}{extras or ''}"
    lines = [line for index, line in enumerate(lines) if index not in runtime_lines]
    lines.insert(runtime_lines[0] if runtime_lines else 0, vendored)
    requirements.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="")
    dockerfile = output / "Dockerfile"
    if dockerfile.is_file():
        try:
            text = vendored_runtime_dockerfile(dockerfile.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ExportError(str(exc)) from exc
        dockerfile.write_text(text, encoding="utf-8", newline="")
    provenance = output / "provenance.yaml"
    provenance.write_text(
        set_app_provenance_runtime(
            provenance.read_text(encoding="utf-8"), AppProvenanceRuntime(revision=revision, source="vendored"),
        ),
        encoding="utf-8", newline="",
    )


def export_bundle(bundle: Path, output: Path, *, vendor_runtime: bool) -> dict[str, object]:
    from mozaiksai.core.runtime.app.provenance import read_bundle_runtime
    from mozaiksai.source_revision import RuntimeRevisionRefused, verify_runtime_published

    bundle, output = bundle.resolve(), output.resolve()
    _check_output(output)
    if output.is_relative_to(bundle):
        raise ExportError("The output directory must be outside the bundle")
    names, skipped = _bundle_files(bundle)
    runtime = read_bundle_runtime(_runtime_files(bundle, names))
    if runtime.source != "pinned":
        raise ExportError("This bundle already ships a vendored Mozaiks runtime; export the bundle it came from")
    if not vendor_runtime:
        asyncio.run(verify_runtime_published(runtime.revision))
        _copy_bundle(bundle, names, output)
        return {"status": "exported", "output": str(output), "runtime": runtime.model_dump(), "skipped": skipped}
    with tempfile.TemporaryDirectory(prefix="mozaiks-vendor-") as temporary:
        wheel = _build_runtime_wheel(_runtime_checkout(), runtime.revision, Path(temporary))
        _copy_bundle(bundle, names, output)
        _vendor_bundle(output, wheel, runtime.revision)
    vendored = read_bundle_runtime(_runtime_files(output, _bundle_files(output)[0]))
    if vendored.revision != runtime.revision or vendored.source != "vendored":
        raise RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "the vendored bundle does not record its runtime")
    return {"status": "exported", "output": str(output), "runtime": vendored.model_dump(), "skipped": skipped}


def run(args) -> int:
    from mozaiksai.source_revision import RuntimeRevisionRefused

    try:
        result = export_bundle(Path(args.bundle_dir), Path(args.output), vendor_runtime=bool(args.vendor_runtime))
    except RuntimeRevisionRefused as refusal:
        print(f"{refusal.message} ({refusal.code})", file=sys.stderr)
        if refusal.detail:
            print(f"Detail: {refusal.detail}", file=sys.stderr)
        if not args.vendor_runtime and refusal.retryable:
            print(
                "To export without publishing that commit, run this command again with --vendor-runtime "
                "from a Mozaiks checkout that contains it.",
                file=sys.stderr,
            )
        return 1
    except (ExportError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    skipped = result["skipped"]
    if isinstance(skipped, list) and skipped:
        print("Left out local files that are not part of the app: " + ", ".join(skipped), file=sys.stderr)
    print(json.dumps(result))
    return 0
