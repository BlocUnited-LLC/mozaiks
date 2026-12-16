"""`mozaiks export` ships a bundle only with the exact runtime that built it."""

from __future__ import annotations

import json
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory_app.workflows.AppGenerator.tools.deployment_contract import (
    generate_deployment_artifacts,
)
from mozaiks_cli.commands import export as export_command
from mozaiks_cli.main import create_parser
from mozaiksai import source_revision
from mozaiksai.core.runtime.app.provenance import (
    AppProvenanceRuntime,
    build_default_app_provenance,
    dump_app_provenance_yaml,
    read_bundle_runtime,
    set_app_provenance_runtime,
)
from mozaiksai.source_revision import RuntimeRevisionRefused, runtime_requirement

ROOT = Path(__file__).resolve().parents[1]


def _write_bundle(root: Path, *, revision: str | None) -> Path:
    provenance = dump_app_provenance_yaml(build_default_app_provenance(
        app_kind="generated", created_mode="factory", workflow="AppGenerator", timestamp="2026-12-15T00:00:00Z",
    ))
    if revision is not None:
        provenance = set_app_provenance_runtime(provenance, AppProvenanceRuntime(revision=revision, source="pinned"))
    files = {
        "app.json": '{"appId": "notes"}\n',
        "provenance.yaml": provenance,
        "requirements.txt": (runtime_requirement(revision) + "\n" if revision else "") + "httpx\n",
        "Dockerfile": generate_deployment_artifacts(
            app_id="notes", deployment_profile="production_container",
            include_dockerfiles=True, include_workflow=False, include_compose=False,
        )["artifacts"]["Dockerfile"],
        "modules/notes/module.yaml": "id: notes\n",
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8", newline="")
    return root


def _args(bundle: Path, output: Path, *, vendor: bool = False) -> SimpleNamespace:
    parsed = create_parser().parse_args(
        ["export", str(bundle), "--output", str(output), *(["--vendor-runtime"] if vendor else [])],
    )
    assert parsed.command == "export"
    return parsed


def _tree(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _bundle_runtime_files(root: Path) -> dict[str, str | bytes]:
    return {name: (root / name).read_text(encoding="utf-8") if not name.startswith("vendor/") else b""
            for name in _tree(root) if name in {"provenance.yaml", "requirements.txt"} or name.startswith("vendor/")}


def _hosted_sale_admission(files: dict[str, str | bytes], *, proof_revision: str) -> str | None:
    """Test-local stand-in for the hosted runtime rule (G10); the real rule lives in the hosted product."""
    try:
        runtime = read_bundle_runtime(files)
    except RuntimeRevisionRefused as refusal:
        return refusal.code
    if runtime.source == "vendored":
        return "RUNTIME_VENDORED"
    if runtime.revision != proof_revision:
        return "RUNTIME_MISMATCH"
    return None


def test_pinned_bundle_with_a_published_runtime_is_copied_unchanged(tmp_path, capsys):
    bundle = _write_bundle(tmp_path / "bundle", revision="f" * 40)
    output = tmp_path / "out"
    assert export_command.run(_args(bundle, output)) == 0
    assert _tree(output) == _tree(bundle)
    result = json.loads(capsys.readouterr().out)
    assert result["runtime"] == {"revision": "f" * 40, "source": "pinned"}
    assert result["skipped"] == []


def test_local_secrets_logs_and_caches_of_a_served_bundle_are_left_out(tmp_path, capsys):
    # `mozaiks serve` creates .env from .env.example and the developer fills in
    # real keys; the host writes logs; Python and Node leave caches.
    bundle = _write_bundle(tmp_path / "bundle", revision="f" * 40)
    canonical = _tree(bundle)
    for relative, text in {
        ".env.example": "OPENAI_API_KEY=\n",
        ".env.production.example": "MONGO_URI=\n",
        ".env": "OPENAI_API_KEY=PLACEHOLDER_SECRET_VALUE\n",
        ".env.local": "MONGO_URI=PLACEHOLDER_SECRET_VALUE\n",
        "modules/notes/.env": "TOKEN=PLACEHOLDER_SECRET_VALUE\n",
        "logs/app.log": "user data\n",
        "modules/notes/backend/__pycache__/service.cpython-313.pyc": "\0",
        "ui/node_modules/pkg/index.js": "module.exports = 1\n",
        ".venv/pyvenv.cfg": "home = x\n",
        "modules/notes/logs/README.md": "a module folder named logs is app content\n",
    }.items():
        (bundle / relative).parent.mkdir(parents=True, exist_ok=True)
        (bundle / relative).write_text(text, encoding="utf-8")
    output = tmp_path / "out"
    assert export_command.run(_args(bundle, output)) == 0
    captured = capsys.readouterr()
    exported = _tree(output)
    assert set(exported) == set(canonical) | {
        ".env.example", ".env.production.example", "modules/notes/logs/README.md",
    }
    assert b"PLACEHOLDER_SECRET_VALUE" not in b"".join(exported.values())
    assert json.loads(captured.out)["skipped"] == [
        ".env", ".env.local", ".venv/", "logs/", "modules/notes/.env", "modules/notes/backend/__pycache__/",
        "ui/node_modules/",
    ]
    assert "Left out local files" in captured.err


def test_what_people_stored_in_a_served_bundle_is_left_out(tmp_path, monkeypatch, capsys):
    # `mozaiks serve .` run in the extracted bundle keeps chat uploads, generated
    # media and stored artifacts in its working directory: other people's files.
    for name in ("UPLOAD_STORAGE_DIR", "MOZAIKS_MEDIA_STORAGE_DIR", "PYTHON_DOTENV_DISABLED"):
        monkeypatch.delenv(name, raising=False)
    bundle = _write_bundle(tmp_path / "bundle", revision="f" * 40)
    canonical = _tree(bundle)
    for relative, text in {
        "uploads/chat-123/customer-contract.pdf": "private\n",
        "generated_media/portrait.png": "private\n",
        "generated_artifacts/notes/build-1/artifact.zip": "private\n",
        "modules/notes/uploads/README.md": "a module folder named uploads is app content\n",
    }.items():
        (bundle / relative).parent.mkdir(parents=True, exist_ok=True)
        (bundle / relative).write_text(text, encoding="utf-8")
    output = tmp_path / "out"
    assert export_command.run(_args(bundle, output)) == 0
    exported = _tree(output)
    assert set(exported) == set(canonical) | {"modules/notes/uploads/README.md"}
    assert json.loads(capsys.readouterr().out)["skipped"] == ["generated_artifacts/", "generated_media/", "uploads/"]


@pytest.mark.parametrize("where", ["shell", "dotenv"])
def test_data_folders_moved_by_settings_inside_the_bundle_are_left_out(tmp_path, monkeypatch, capsys, where):
    for name in ("UPLOAD_STORAGE_DIR", "MOZAIKS_MEDIA_STORAGE_DIR", "PYTHON_DOTENV_DISABLED"):
        monkeypatch.delenv(name, raising=False)
    bundle = _write_bundle(tmp_path / "bundle", revision="f" * 40)
    canonical = _tree(bundle)
    settings = {"UPLOAD_STORAGE_DIR": "data/chat_files", "MOZAIKS_MEDIA_STORAGE_DIR": str(bundle / "media_store")}
    if where == "shell":
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
    else:
        # As `mozaiks serve` reads them: from the bundle's own .env.
        (bundle / ".env").write_text("".join(f"{name}={value}\n" for name, value in settings.items()), encoding="utf-8")
    for relative in ("data/chat_files/chat-1/a.pdf", "media_store/b.png"):
        (bundle / relative).parent.mkdir(parents=True, exist_ok=True)
        (bundle / relative).write_text("private\n", encoding="utf-8")
    (bundle / "data/contract.json").write_text("{}\n", encoding="utf-8")
    output = tmp_path / "out"
    assert export_command.run(_args(bundle, output)) == 0
    assert set(_tree(output)) == set(canonical) | {"data/contract.json"}
    skipped = json.loads(capsys.readouterr().out)["skipped"]
    assert {"data/chat_files/", "media_store/"} <= set(skipped)


def test_a_data_folder_that_is_the_bundle_itself_is_refused(tmp_path, monkeypatch, capsys):
    bundle = _write_bundle(tmp_path / "bundle", revision="f" * 40)
    monkeypatch.setenv("UPLOAD_STORAGE_DIR", str(bundle))
    assert export_command.run(_args(bundle, tmp_path / "out")) == 1
    assert "UPLOAD_STORAGE_DIR names the app folder itself" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_runtime_line_with_extras_is_exported_and_vendored_with_them(tmp_path, monkeypatch, runtime_checkout, capsys):
    repo, commit = runtime_checkout
    monkeypatch.setattr(export_command, "_runtime_checkout", lambda: repo)
    bundle = _write_bundle(tmp_path / "bundle", revision=commit)
    # The documented Key Vault edit: same commit, with the azure extra.
    (bundle / "requirements.txt").write_text(
        runtime_requirement(commit).replace("mozaiks @", "mozaiks[azure] @") + "\nhttpx\n", encoding="utf-8",
    )
    assert read_bundle_runtime(_bundle_runtime_files(bundle)) == AppProvenanceRuntime(revision=commit, source="pinned")
    assert export_command.run(_args(bundle, tmp_path / "pinned")) == 0, capsys.readouterr().err
    assert export_command.run(_args(bundle, tmp_path / "vendored", vendor=True)) == 0, capsys.readouterr().err
    wheel = next((tmp_path / "vendored" / "vendor").glob("mozaiks-*.whl")).name
    requirements = (tmp_path / "vendored" / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert requirements == [f"./vendor/{wheel}[azure]", "httpx"]
    assert read_bundle_runtime(_bundle_runtime_files(tmp_path / "vendored")).source == "vendored"


def test_bundle_without_a_recorded_runtime_is_refused(tmp_path, capsys):
    bundle = _write_bundle(tmp_path / "bundle", revision=None)
    assert export_command.run(_args(bundle, tmp_path / "out")) == 1
    assert "(RUNTIME_REVISION_UNKNOWN)" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_unpublished_runtime_is_refused_with_the_vendoring_hint(tmp_path, monkeypatch, capsys):
    async def fork_only(commit, *, transport=None):
        return 200, "ahead"

    monkeypatch.setattr(source_revision, "_mainline_status", fork_only)
    bundle = _write_bundle(tmp_path / "bundle", revision="f" * 40)
    assert export_command.run(_args(bundle, tmp_path / "out")) == 1
    error = capsys.readouterr().err
    assert source_revision.RUNTIME_REFUSAL_MESSAGES["RUNTIME_REVISION_UNPUBLISHED"] in error
    assert "--vendor-runtime" in error
    assert not (tmp_path / "out").exists()


def test_nonempty_output_is_refused(tmp_path, capsys):
    bundle = _write_bundle(tmp_path / "bundle", revision="f" * 40)
    output = tmp_path / "out"
    output.mkdir()
    (output / "keep.txt").write_text("existing", encoding="utf-8")
    assert export_command.run(_args(bundle, output)) == 1
    assert "new or empty directory" in capsys.readouterr().err
    assert _tree(output) == {"keep.txt": b"existing"}


@pytest.fixture
def runtime_checkout(tmp_path: Path) -> tuple[Path, str]:
    """A tiny Mozaiks checkout that builds with the real setup.py."""
    repo = tmp_path / "mozaiks-checkout"
    (repo / "mozaiksai").mkdir(parents=True)
    (repo / "chat-ui/src").mkdir(parents=True)
    (repo / "setup.py").write_bytes((ROOT / "setup.py").read_bytes())
    (repo / "pyproject.toml").write_text('[project]\nname = "mozaiks"\nversion = "0.0.0"\n', encoding="utf-8")
    (repo / "MANIFEST.in").write_text("recursive-include chat-ui/src *\n", encoding="utf-8")
    (repo / "mozaiksai/__init__.py").write_text("", encoding="utf-8")
    (repo / "chat-ui/src/index.js").write_text("export const ui = true;\n", encoding="utf-8")

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "--quiet")
    for key, value in (("core.autocrlf", "false"), ("commit.gpgsign", "false"),
                       ("user.name", "Vendor Test"), ("user.email", "vendor-test@example.invalid")):
        git("config", key, value)
    git("add", ".")
    git("commit", "--quiet", "-m", "runtime fixture")
    return repo, git("rev-parse", "HEAD")


def test_vendored_runtime_is_built_from_the_recorded_commit(tmp_path, monkeypatch, runtime_checkout, capsys):
    repo, commit = runtime_checkout
    # A later local edit must not reach the wheel: it is built from the commit.
    (repo / "mozaiksai/__init__.py").write_text("UNCOMMITTED = True\n", encoding="utf-8")
    monkeypatch.setattr(export_command, "_runtime_checkout", lambda: repo)
    published = tmp_path / "published"
    pinned = _write_bundle(tmp_path / "bundle", revision=commit)
    assert export_command.run(_args(pinned, published)) == 0
    output = tmp_path / "vendored"
    before = _tree(pinned)
    capsys.readouterr()
    assert export_command.run(_args(pinned, output, vendor=True)) == 0, capsys.readouterr().err

    wheels = sorted((output / "vendor").glob("mozaiks-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as wheel:
        assert json.loads(wheel.read("mozaiksai/_build_revision.json")) == {
            "schema_version": "mozaiks.source_revision.v1", "commit": commit,
        }
        assert wheel.read("mozaiksai/__init__.py") == b""
    requirements = (output / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert requirements == [f"./vendor/{wheels[0].name}", "httpx"]
    dockerfile = (output / "Dockerfile").read_text(encoding="utf-8").splitlines()
    copy = dockerfile.index("COPY requirements.txt ./")
    assert dockerfile[copy + 1] == "COPY vendor/ ./vendor/"
    runtime = read_bundle_runtime(_bundle_runtime_files(output))
    assert runtime == AppProvenanceRuntime(revision=commit, source="vendored")
    assert _tree(pinned) == before  # the input bundle is untouched

    # The hosted sale rule refuses the vendored runtime and admits the pinned one.
    assert _hosted_sale_admission(_bundle_runtime_files(output), proof_revision=commit) == "RUNTIME_VENDORED"
    assert _hosted_sale_admission(_bundle_runtime_files(published), proof_revision=commit) is None
    assert _hosted_sale_admission(_bundle_runtime_files(published), proof_revision="e" * 40) == "RUNTIME_MISMATCH"
    unpinned = _write_bundle(tmp_path / "unpinned", revision=None)
    assert _hosted_sale_admission(_bundle_runtime_files(unpinned), proof_revision=commit) == "RUNTIME_REVISION_UNKNOWN"

    # A vendored bundle is not vendored or exported again.
    assert export_command.run(_args(output, tmp_path / "again", vendor=True)) == 1
    assert "already ships a vendored" in capsys.readouterr().err


@pytest.mark.parametrize("bundle_revision", ["missing_commit", "refused_build"])
def test_vendoring_requires_a_recorded_commit_in_the_local_checkout(tmp_path, monkeypatch, runtime_checkout, capsys, bundle_revision):
    repo, _ = runtime_checkout
    monkeypatch.setattr(export_command, "_runtime_checkout", lambda: repo)
    bundle = _write_bundle(tmp_path / "bundle", revision="e" * 40 if bundle_revision == "missing_commit" else None)
    assert export_command.run(_args(bundle, tmp_path / "out", vendor=True)) == 1
    assert "(RUNTIME_REVISION_UNKNOWN)" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_wheel_build_failure_names_the_exact_build_requirements(tmp_path, monkeypatch, runtime_checkout, capsys):
    # The repo venv once held setuptools older than pyproject requires; the
    # message must name the version, not only "setuptools and wheel".
    repo, _ = runtime_checkout
    (repo / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=999.0.0", "wheel"]\nbuild-backend = "setuptools.build_meta"\n'
        '\n[project]\nname = "mozaiks"\nversion = "0.0.0"\n', encoding="utf-8",
    )
    subprocess.run(["git", "commit", "--quiet", "-am", "newer setuptools"], cwd=repo, check=True, capture_output=True)
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True,
                            text=True).stdout.strip()
    monkeypatch.setattr(export_command, "_runtime_checkout", lambda: repo)
    bundle = _write_bundle(tmp_path / "bundle", revision=commit)
    assert export_command.run(_args(bundle, tmp_path / "out", vendor=True)) == 1
    error = capsys.readouterr().err
    assert "setuptools>=999.0.0, wheel" in error
    assert '-m pip install "setuptools>=999.0.0" "wheel"' in error
