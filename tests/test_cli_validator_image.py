"""Local Studio validator admission through the CLI and both real HTTP routes."""

import os
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from mozaiks_cli import studio_launcher
from mozaiks_cli.main import main
from mozaiksai import source_revision
from mozaiksai.core.auth import UserPrincipal
from mozaiksai.core.workflow.pack.config import load_global_pack_graph
from mozaiksai.hosts import studio, studio_model_policy
from mozaiksai.hosts.routers import transitions
from mozaiksai.source_revision import image_runtime_revision

IMAGE = "sha256:" + "a" * 64
PIN = "MOZAIKS_APP_RUNTIME_IMAGE_ID"
REV = "1" * 40
MANUAL = "/api/workflows/trigger"
SELECTOR = "/api/transitions/resolve"


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("_MOZAIKS_CLI_STUDIO", "1")
    monkeypatch.delenv(PIN, raising=False)
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    record = dict(
        build_registry_id="draft1", owner_user_id="owner", chat_app_id="factory",
        app_id="newapp", lifecycle_state="draft",
    )
    registry = AsyncMock(return_value={"app": record})
    monkeypatch.setattr(studio.AppRegistryService, "get_app_record", registry)
    principal = UserPrincipal(
        user_id="owner", app_id="factory", roles=[], scopes=["access_as_user"],
        email=None, name=None, raw_claims={}, auth_provenance="token_validated",
    )
    for dependency in (studio.require_studio_user, transitions.require_user_scope):
        monkeypatch.setitem(studio.app.dependency_overrides, dependency, lambda: principal)
    pack = load_global_pack_graph(Path(__file__).resolve().parents[1] / "factory_app/workflows")
    assert pack is not None
    monkeypatch.setattr(transitions, "_load_pack_graph_or_404", lambda: pack)
    select = AsyncMock(return_value="gemini")
    monkeypatch.setattr(studio, "select_studio_model", select)
    monkeypatch.setattr(studio_model_policy, "select_studio_model", select)
    launch = AsyncMock(side_effect=HTTPException(204))
    monkeypatch.setattr(transitions, "launch_transition", launch)
    monkeypatch.setattr(studio, "prepare_routed_workflow_launch", launch)
    inspect = Mock(return_value=REV)
    monkeypatch.setattr(source_revision, "image_runtime_revision", inspect)
    monkeypatch.setattr(source_revision, "current_runtime_revision", lambda: source_revision.RuntimeRevision(REV, "git_checkout"))

    def post(url, **kwargs):
        body = (dict(trigger_source="manual", workflow_id="ValueEngine") if url == MANUAL
                else dict(transition_id="app_type_selector", option_id="greenfield_app"))
        body.update(build_registry_id="draft1")
        body.update(kwargs)
        return TestClient(studio.app).post(url, json=body)

    return SimpleNamespace(post=post, record=record, registry=registry, launch=launch, select=select, inspect=inspect)


@pytest.mark.parametrize("url", [MANUAL, SELECTOR])
def test_fresh_start_refused_before_dispatch(local, url):
    response = local.post(url)
    assert response.status_code == 409, response.text
    assert "--build-validator" in response.json()["detail"]
    local.registry.assert_awaited_once_with(build_registry_id="draft1", owner_user_id="owner")
    assert local.select.await_count == int(url == SELECTOR)
    local.launch.assert_not_awaited()


@pytest.mark.parametrize("url", [MANUAL, SELECTOR])
@pytest.mark.parametrize("label", [REV, None, "2" * 40])
def test_exact_runtime_required(local, monkeypatch, url, label):
    monkeypatch.setenv(PIN, IMAGE)
    local.inspect.return_value = label
    response = local.post(url)
    local.inspect.assert_called_once_with(IMAGE)
    assert response.status_code == (204 if label == REV else 409), response.text
    assert local.launch.await_count == int(label == REV)


@pytest.mark.parametrize("url", [MANUAL, SELECTOR])
@pytest.mark.parametrize("field", ["owner_user_id", "chat_app_id", "build_registry_id"])
def test_wrong_scope_never_probes_docker(local, monkeypatch, field, url):
    local.record[field] = "foreign"
    monkeypatch.setenv(PIN, IMAGE)
    assert local.post(url).status_code == 404
    local.inspect.assert_not_called()
    local.launch.assert_not_awaited()


@pytest.mark.parametrize("url", [MANUAL, SELECTOR])
@pytest.mark.parametrize("prior", [
    {"current_build_run": {"build_id": "earlier"}},
    {"artifact_version_id": "existing"},
    {"genesis_import": {"status": "reserved"}},
])
def test_nonempty_drafts_keep_original_launch_policy(local, url, prior):
    local.record.update(prior)
    # 204 is the stop sentinel at the existing launcher, not actual permission to launch.
    assert local.post(url).status_code == 204
    local.launch.assert_awaited_once()


def test_recovery_and_nonlocal_hosts_never_enter_the_check(local, monkeypatch):
    assert local.post(SELECTOR, option_id="brownfield_app").status_code == 204
    assert local.post(SELECTOR, source_chat_id="prior").status_code == 204
    local.registry.assert_not_awaited()
    local.record.update(active_chat_id="prior")
    assert local.post(SELECTOR).status_code == 204
    saved = AsyncMock(return_value={"chat_id": "prior"})
    monkeypatch.setattr(studio, "_open_saved_value_idea", saved)
    assert local.post(MANUAL, action_id=studio.OPEN_VALUE_IDEA).status_code == 200
    saved.assert_awaited_once()
    monkeypatch.setattr(studio, "_failed_workflow_retry_contribution", AsyncMock(side_effect=ValueError("retry path")))
    assert local.post(MANUAL, retry_failed=True).json()["detail"] == "retry path"
    scope = SimpleNamespace(repo=SimpleNamespace(get_owned_chat_binding=AsyncMock(return_value={"owner": "owner"})),
                            get_app_record=local.registry)
    monkeypatch.setattr(studio, "_get_app_registry_service", lambda: scope)
    assert local.post(MANUAL).status_code == 204
    assert local.post(MANUAL, source_chat_id="prior").status_code == 204
    local.record.pop("active_chat_id")
    monkeypatch.delenv("_MOZAIKS_CLI_STUDIO")
    assert local.post(SELECTOR).status_code == 204
    assert local.post(MANUAL).status_code == 204


def test_selector_follows_server_route_and_policy(local, monkeypatch):
    assert local.post(SELECTOR, context_variables={"app_type": "brownfield_app"}).status_code == 409
    pack = transitions._load_pack_graph_or_404()
    selector = next(t for t in pack.transitions if t.id == "app_type_selector")
    option = next(o for o in selector.options if o.id == "greenfield_app")
    monkeypatch.setattr(option, "sequence", "other")
    assert local.post(SELECTOR).status_code == 204
    local.select.side_effect = HTTPException(422, "model unavailable")
    assert local.post(SELECTOR).status_code == 422
    assert local.registry.await_count == 1


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    for key in (PIN, "_MOZAIKS_CLI_STUDIO", "PYTHON_DOTENV_DISABLED"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("AUTH_ANON_ACCESS", "local")
    shell = tmp_path / "web_shell"
    shell.mkdir()
    (shell / "package.json").write_text("{}")
    (shell / "node_modules").mkdir()
    monkeypatch.setattr(studio_launcher, "resolve_web_shell_root", lambda: shell)
    monkeypatch.setattr(studio_launcher, "_http_ready", lambda url: False)
    monkeypatch.setattr(studio_launcher, "_wait_for_url", lambda *args, **kw: True)
    monkeypatch.setattr(studio_launcher, "_assert_mongo_ready", lambda *args, **kw: None)
    monkeypatch.setattr(studio_launcher.shutil, "which", lambda *a, **kw: "npm")
    spawn = Mock(return_value=SimpleNamespace(pid=1234))
    monkeypatch.setattr(studio_launcher, "_spawn_process", spawn)
    monkeypatch.setattr(source_revision, "current_runtime_revision", lambda: source_revision.RuntimeRevision(REV, "git_checkout"))
    monkeypatch.setattr(source_revision, "image_runtime_revision", lambda image: REV if image == IMAGE else None)
    from mozaiks_cli import validator_image

    build = Mock(return_value=IMAGE)
    monkeypatch.setattr(validator_image, "_build_image", build)
    workspace = tmp_path / "example"

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["mozaiks", *args, "--dir", str(workspace), "--no-browser"])
        main()

    return SimpleNamespace(run=run, workspace=workspace, spawn=spawn, build=build)


def test_cli_build_is_explicit_backend_only_and_reuse_does_not_change_it(cli, monkeypatch, capsys):
    cli.run("quickstart")
    cli.build.assert_not_called()
    assert "--build-validator" in capsys.readouterr().err
    assert not cli.spawn.call_args_list[0].kwargs["env"].get(PIN)
    cli.spawn.reset_mock()
    cli.run("studio", "--open", "--build-validator")
    cli.build.assert_called_once_with(REV)
    backend, frontend = cli.spawn.call_args_list
    assert backend.kwargs["env"][PIN] == IMAGE
    assert backend.kwargs["env"]["_MOZAIKS_CLI_STUDIO"] == "1"
    assert not frontend.kwargs["env"].get(PIN) and "_MOZAIKS_CLI_STUDIO" not in frontend.kwargs["env"]
    assert not os.environ.get(PIN)
    monkeypatch.setattr(studio_launcher, "_http_ready", lambda url: True)
    cli.run("studio", "--open", "--build-validator")
    assert "Reusing" in capsys.readouterr().err
    assert cli.build.call_count == 1 and cli.spawn.call_count == 2


def test_quickstart_prepares_before_spawn(cli):
    cli.run("quickstart", "--build-validator")
    cli.build.assert_called_once_with(REV)
    assert cli.spawn.call_args_list[0].kwargs["env"][PIN] == IMAGE


def test_explicit_pin_precedence_and_no_silent_rebuild(cli, monkeypatch):
    cli.workspace.mkdir()
    (cli.workspace / ".env").write_text(f'export {PIN}="moving:tag" # invalid\n', encoding="utf-8")
    with pytest.raises(SystemExit) as refusal:
        cli.run("quickstart", "--build-validator")
    assert refusal.value.code == 1
    cli.spawn.assert_not_called()
    monkeypatch.setenv(PIN, IMAGE)
    cli.run("studio", "--open", "--build-validator")
    assert cli.spawn.call_args_list[0].kwargs["env"][PIN] == IMAGE
    cli.build.assert_not_called()


@pytest.mark.parametrize("problem", ["wheel", "dirty", "no_docker", "no_id", "changed", "wrong_label", None])
def test_checkout_image_provenance(monkeypatch, tmp_path, problem):
    from mozaiks_cli import validator_image

    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True).stdout.strip().decode()

    git("init", "-q")
    (tmp_path / "mozaiksai").mkdir()
    src = tmp_path / "mozaiksai/example.py"
    src.write_bytes(b"reviewed\n")
    recipe = tmp_path / "infra/docker/Dockerfile.preview"
    recipe.parent.mkdir(parents=True)
    recipe.write_bytes(b"FROM scratch\n")
    git("add", "mozaiksai", "infra")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "fixture")
    commit = git("rev-parse", "HEAD")
    (tmp_path / ".env").write_bytes(b"ignored")
    recipe.write_bytes(b"uncommitted")
    if problem == "dirty":
        src.write_bytes(b"dirty")
    monkeypatch.setattr(validator_image, "_runtime_checkout", lambda: tmp_path)
    # Use the real label reader instead of conftest's fixed fixture revision.
    monkeypatch.setattr(source_revision, "image_runtime_revision", image_runtime_revision)
    monkeypatch.setattr(source_revision, "_PROCESS_REVISION", None)
    monkeypatch.setattr(source_revision, "_resolve_process_revision", lambda: (
        source_revision.RuntimeRevision(commit, "installed_revision_file") if problem == "wheel"
        else source_revision._git_revision(tmp_path, os.environ)
    ))
    for key in ("DOCKER_HOST", "BUILDX_BUILDER", "OPENAI_API_KEY", "GIT_DIR"):
        monkeypatch.setenv(key, "untrusted")
    original = subprocess.run
    calls = []

    def simulate(command, **kwargs):
        if command[0] != "docker":
            return original(command, **kwargs)
        calls.append(command)
        assert "untrusted" not in kwargs["env"].values()
        endpoint = command[command.index("--host") + 1]
        assert endpoint == ("npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock")
        if "build" in command:
            if problem == "no_docker":
                raise FileNotFoundError
            assert command[-1] == "-" and f"MOZAIKS_SOURCE_REVISION={commit}" in command
            with tarfile.open(fileobj=kwargs["stdin"]) as archive:
                assert ".env" not in archive.getnames()
                assert archive.extractfile("infra/docker/Dockerfile.preview").read() == b"FROM scratch\n"
            if problem != "no_id":
                Path(command[command.index("--iidfile") + 1]).write_text(IMAGE)
            if problem == "changed":
                src.write_bytes(b"changed during build")
            return subprocess.CompletedProcess(command, 0)
        assert "inspect" in command and command[-1] == IMAGE
        label = REV if problem == "wrong_label" else commit
        return subprocess.CompletedProcess(command, 0, stdout=f"{IMAGE} {label}\n")

    monkeypatch.setattr(subprocess, "run", simulate)
    if problem:
        with pytest.raises(RuntimeError):
            validator_image.prepare_validator({})
        if problem in {"dirty", "wheel"}:
            assert not calls
    else:
        assert validator_image.prepare_validator({}) == IMAGE
        assert len(calls) == 2
