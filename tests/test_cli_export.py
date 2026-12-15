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
    assert json.loads(capsys.readouterr().out)["runtime"] == {"revision": "f" * 40, "source": "pinned"}


def test_bundle_without_a_recorded_runtime_is_refused(tmp_path, capsys):
    bundle = _write_bundle(tmp_path / "bundle", revision=None)
    assert export_command.run(_args(bundle, tmp_path / "out")) == 1
    assert "(RUNTIME_REVISION_UNKNOWN)" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_unpublished_runtime_is_refused_with_the_vendoring_hint(tmp_path, monkeypatch, capsys):
    async def missing(url, *, transport=None):
        return 404

    monkeypatch.setattr(source_revision, "_archive_status", missing)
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
