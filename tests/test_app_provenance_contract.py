from __future__ import annotations

import json

import pytest
import yaml

from mozaiksai.core.runtime.app import AppLoader, AppLoadError
from mozaiksai.core.runtime.app.provenance import (
    AppProvenanceLoadError,
    AppProvenanceRuntime,
    build_default_app_provenance,
    dump_app_provenance_yaml,
    load_app_provenance,
    read_bundle_runtime,
    set_app_provenance_runtime,
    write_app_provenance,
)
from mozaiksai.source_revision import (
    RuntimeRevisionRefused,
    runtime_requirement,
    unpinned_runtime_comment,
)


def test_default_app_provenance_round_trips(tmp_path) -> None:
    provenance = build_default_app_provenance(
        app_kind="generated",
        created_mode="factory",
        workflow="AppGenerator",
        workflow_sequence="full_build",
        overlays={"dashboard": "dashboard/dashboard.yaml"},
    )

    path = write_app_provenance(tmp_path, provenance)
    loaded = load_app_provenance(tmp_path)

    assert path.name == "provenance.yaml"
    assert loaded is not None
    assert loaded.app_kind == "generated"
    assert loaded.created_with.mode == "factory"
    assert loaded.created_with.workflow == "AppGenerator"
    assert loaded.contracts["dashboard"] == "mozaiks.dashboard.v1"
    assert loaded.overlays["dashboard"] == "dashboard/dashboard.yaml"


def test_missing_app_provenance_is_optional(tmp_path) -> None:
    assert load_app_provenance(tmp_path) is None

    with pytest.raises(AppProvenanceLoadError, match="provenance.yaml not found"):
        load_app_provenance(tmp_path, required=True)


@pytest.mark.parametrize("path", ["../secret.yaml", "/tmp/app.yaml", "C:/Repos/app.yaml", "https://example.test/app.yaml"])
def test_app_provenance_rejects_unsafe_overlay_paths(path: str) -> None:
    with pytest.raises(ValueError, match="overlays"):
        build_default_app_provenance(
            app_kind="generated",
            created_mode="factory",
            overlays={"dashboard": path},
        )


def test_app_provenance_yaml_omits_null_fields() -> None:
    payload = yaml.safe_load(
        dump_app_provenance_yaml(
            build_default_app_provenance(
                app_kind="hand_authored",
                created_mode="cli",
            )
        )
    )

    assert "workflow" not in payload["created_with"]
    assert "last_refined_with" not in payload


@pytest.mark.asyncio
async def test_app_loader_loads_optional_provenance(tmp_path) -> None:
    (tmp_path / "app.json").write_text(json.dumps({"appName": "Demo"}), encoding="utf-8")
    write_app_provenance(
        tmp_path,
        build_default_app_provenance(
            app_kind="hand_authored",
            created_mode="cli",
            overlays={"refinement_policy": "config/refinement_policy.yaml"},
        ),
    )

    result = await AppLoader.load(str(tmp_path))

    assert result.provenance is not None
    assert result.provenance.app_kind == "hand_authored"
    assert result.provenance.overlays["refinement_policy"] == "config/refinement_policy.yaml"


@pytest.mark.asyncio
async def test_app_loader_rejects_invalid_provenance(tmp_path) -> None:
    (tmp_path / "app.json").write_text(json.dumps({"appName": "Demo"}), encoding="utf-8")
    (tmp_path / "provenance.yaml").write_text(
        """
        schema_version: mozaiks.provenance.v1
        app_kind: generated
        created_with:
          mode: factory
        overlays:
          dashboard: ../dashboard.yaml
        """,
        encoding="utf-8",
    )

    with pytest.raises(AppLoadError, match="Invalid provenance.yaml"):
        await AppLoader.load(str(tmp_path))


def _generated_provenance_text() -> str:
    return dump_app_provenance_yaml(build_default_app_provenance(
        app_kind="generated", created_mode="factory", workflow="AppGenerator", timestamp="2026-12-15T00:00:00Z",
    ))


def test_runtime_round_trips_and_absent_runtime_keeps_existing_bytes(tmp_path) -> None:
    unpinned_text = _generated_provenance_text()
    assert "runtime" not in yaml.safe_load(unpinned_text)
    assert set_app_provenance_runtime(unpinned_text, None) == unpinned_text  # unchanged bytes, not re-serialized

    pinned = set_app_provenance_runtime(unpinned_text, AppProvenanceRuntime(revision="a" * 40, source="pinned"))
    assert yaml.safe_load(pinned)["runtime"] == {"revision": "a" * 40, "source": "pinned"}
    (tmp_path / "provenance.yaml").write_text(pinned, encoding="utf-8")
    assert load_app_provenance(tmp_path).runtime == AppProvenanceRuntime(revision="a" * 40, source="pinned")
    assert set_app_provenance_runtime(pinned, None) == unpinned_text


@pytest.mark.parametrize("runtime", [
    {"revision": "A" * 40, "source": "pinned"},
    {"revision": "a" * 39, "source": "pinned"},
    {"revision": "a" * 40, "source": "pypi"},
    {"revision": "a" * 40, "source": "pinned", "url": "https://example.invalid"},
])
def test_invalid_runtime_is_rejected(tmp_path, runtime) -> None:
    payload = yaml.safe_load(_generated_provenance_text())
    (tmp_path / "provenance.yaml").write_text(yaml.safe_dump({**payload, "runtime": runtime}), encoding="utf-8")
    with pytest.raises(AppProvenanceLoadError, match="runtime"):
        load_app_provenance(tmp_path)


def test_bundle_runtime_requires_requirements_to_install_the_recorded_revision() -> None:
    pinned = set_app_provenance_runtime(
        _generated_provenance_text(), AppProvenanceRuntime(revision="a" * 40, source="pinned"),
    )
    good = {"provenance.yaml": pinned, "requirements.txt": runtime_requirement("a" * 40) + "\nhttpx\n"}
    assert read_bundle_runtime(good) == AppProvenanceRuntime(revision="a" * 40, source="pinned")
    for files in (
        {"requirements.txt": good["requirements.txt"]},
        {**good, "provenance.yaml": _generated_provenance_text()},
        {**good, "requirements.txt": "mozaiks==0.2.0\n"},
        {**good, "requirements.txt": runtime_requirement("b" * 40) + "\n"},
        {**good, "requirements.txt": good["requirements.txt"] + "mozaiks==0.2.0\n"},
        {"provenance.yaml": pinned},
    ):
        with pytest.raises(RuntimeRevisionRefused) as refused:
            read_bundle_runtime(files)
        assert refused.value.code == "RUNTIME_REVISION_UNKNOWN"
    vendored = set_app_provenance_runtime(pinned, AppProvenanceRuntime(revision="a" * 40, source="vendored"))
    wheel = "vendor/mozaiks-0.2.0-py3-none-any.whl"
    assert read_bundle_runtime({
        "provenance.yaml": vendored, "requirements.txt": f"./{wheel}\nhttpx\n", wheel: b"wheel",
    }).source == "vendored"
    with pytest.raises(RuntimeRevisionRefused):
        read_bundle_runtime({"provenance.yaml": vendored, "requirements.txt": f"./{wheel}\n"})


@pytest.mark.parametrize("line", [
    "git+https://github.com/someone/mozaiks.git",
    "https://github.com/someone/mozaiks/archive/main.zip",
    "./vendor/mozaiks-0.2.0.tar.gz",
    "-e ../mozaiks",
    "--extra-index-url https://example.invalid/simple",
    "-r more-requirements.txt",
])
def test_bundle_runtime_refuses_any_line_that_could_install_mozaiks_from_elsewhere(line) -> None:
    # Only the recorded runtime line may install Mozaiks; the name check alone
    # cannot see what a link, a path or another index installs.
    pinned = set_app_provenance_runtime(
        _generated_provenance_text(), AppProvenanceRuntime(revision="a" * 40, source="pinned"),
    )
    requirements = f"{runtime_requirement('a' * 40)}\nhttpx>=0.27 ; python_version >= '3.11'\n# a comment\n"
    assert read_bundle_runtime({"provenance.yaml": pinned, "requirements.txt": requirements}).source == "pinned"
    with pytest.raises(RuntimeRevisionRefused) as refused:
        read_bundle_runtime({"provenance.yaml": pinned, "requirements.txt": requirements + line + "\n"})
    assert (refused.value.code, refused.value.reason) == ("RUNTIME_REVISION_UNKNOWN", "requirement_outside_index")
    assert "Python Package Index" in refused.value.message


@pytest.mark.parametrize("line", ["mozaiksai", "MozaiksAI==0.2.0", "mozaiks-cli", "factory_app>=1", "logs"])
def test_bundle_runtime_refuses_an_index_package_named_like_part_of_mozaiks(line) -> None:
    # pip lets one distribution overwrite another's files, so a package of a
    # Mozaiks package's name could replace the runtime even from the index.
    pinned = set_app_provenance_runtime(
        _generated_provenance_text(), AppProvenanceRuntime(revision="a" * 40, source="pinned"),
    )
    requirements = f"{runtime_requirement('a' * 40)}\nhttpx\n{line}\n"
    with pytest.raises(RuntimeRevisionRefused) as refused:
        read_bundle_runtime({"provenance.yaml": pinned, "requirements.txt": requirements})
    assert (refused.value.code, refused.value.reason) == (
        "RUNTIME_REVISION_UNKNOWN", "requirement_names_runtime_package",
    )
    assert "part of Mozaiks itself" in refused.value.message


@pytest.mark.parametrize("provenance", [True, False])
def test_bundle_without_a_runtime_names_the_refusal_its_build_recorded(provenance) -> None:
    # The GitHub export and `mozaiks export` read the bundle, not the build
    # record; they give the same reason as the Launch page.
    refusal = RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "x", reason="factory_elsewhere")
    files = {"requirements.txt": f"{unpinned_runtime_comment(refusal)}\nhttpx\n"}
    if provenance:
        files["provenance.yaml"] = _generated_provenance_text()
    with pytest.raises(RuntimeRevisionRefused) as refused:
        read_bundle_runtime(files)
    assert (refused.value.code, refused.value.reason) == ("RUNTIME_REVISION_UNKNOWN", "factory_elsewhere")
    mismatch = RuntimeRevisionRefused("RUNTIME_REVISION_MISMATCH", "y")
    with pytest.raises(RuntimeRevisionRefused) as refused:
        read_bundle_runtime({**files, "requirements.txt": f"{unpinned_runtime_comment(mismatch)}\n"})
    assert refused.value.code == "RUNTIME_REVISION_MISMATCH"


def test_bundle_built_before_pinning_says_so() -> None:
    with pytest.raises(RuntimeRevisionRefused) as refused:
        read_bundle_runtime({"provenance.yaml": _generated_provenance_text(), "requirements.txt": "mozaiks==0.2.0\n"})
    assert (refused.value.code, refused.value.reason) == ("RUNTIME_REVISION_UNKNOWN", "built_before_pinning")
    assert "built before" in refused.value.message
