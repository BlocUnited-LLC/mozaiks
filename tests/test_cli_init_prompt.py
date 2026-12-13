import json
import shutil
from argparse import Namespace

import pytest
import yaml

from mozaiks_cli.commands import add as add_command
from mozaiks_cli.commands import init_command
from mozaiks_cli.main import create_parser
from mozaiksai.core.runtime.app.loader import AppLoader
from mozaiksai.resources import resolve_factory_app_root


def _load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_init_parser_leaves_name_unset_when_omitted() -> None:
    args = create_parser().parse_args(["init", "chat"])

    assert args.name is None
    assert args.directory is None
    assert args.starter is False


def test_init_with_custom_factory_without_billing_offering(monkeypatch, tmp_path) -> None:
    source = resolve_factory_app_root()
    custom = tmp_path / "custom-factory"
    for directory in ("app/config", "app/brand"):
        shutil.copytree(source / directory, custom / directory)
    monkeypatch.setenv("MOZAIKS_FACTORY_APP_PATH", str(custom))

    project = tmp_path / "project"
    result = init_command.create_scaffold(target_dir=project, preset="chat", app_name="Custom Factory")

    assert result == project
    assert _load_json(project / "app/app.json")["appName"] == "Custom Factory"
    assert not (project / "build_context").exists()


def test_add_parser_accepts_modules_feature() -> None:
    args = create_parser().parse_args(["add", "modules"])

    assert args.feature == "modules"


def test_init_command_prompts_for_name_when_missing(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("builtins.input", lambda _: "prompted-app")
    monkeypatch.chdir(tmp_path)

    init_command.run(Namespace(preset="chat", name=None, directory=None, starter=False))

    target_dir = tmp_path / "prompted-app"
    app_json = _load_json(target_dir / "app" / "app.json")
    provenance = yaml.safe_load((target_dir / "app" / "provenance.yaml").read_text(encoding="utf-8"))
    ai_json = _load_json(target_dir / "app" / "config" / "ai.json")
    control_plane_runtime = (target_dir / "app" / "config" / "refinement_policy.yaml").read_text(encoding="utf-8")
    shell_json = _load_json(target_dir / "app" / "config" / "shell.json")
    assert app_json["appName"] == "prompted-app"
    assert provenance["schema_version"] == "mozaiks.provenance.v1"
    assert provenance["app_kind"] == "hand_authored"
    assert provenance["created_with"]["mode"] == "cli"
    assert provenance["contracts"]["dashboard"] == "mozaiks.dashboard.v1"
    assert provenance["overlays"]["refinement_policy"] == "config/refinement_policy.yaml"
    assert ai_json["workflows"]["entry_point"] == "ValueEngine"
    assert "control_plane" not in ai_json
    assert "enabled: true" in control_plane_runtime
    assert "app_context" not in ai_json
    assert (target_dir / "app" / "config" / "ai.json").exists()
    assert (target_dir / "app" / "config" / "shell.json").exists()
    assert shell_json["header"]["actions"]
    assert shell_json["notifications"]["show"] is True
    assert (target_dir / "app" / "brand" / "theme_config.json").exists()
    assert (target_dir / "app" / "ui" / "route_manifest.json").exists()
    assert (target_dir / "requirements.txt").exists()
    assert (target_dir / ".env.example").exists()
    assert (target_dir / ".gitignore").exists()
    assert (target_dir / "README.md").exists()
    assert (target_dir / "AGENTS.md").exists()
    assert (target_dir / "CLAUDE.md").exists()
    assert (target_dir / ".claude" / "rules" / "modules.md").exists()
    assert (target_dir / ".claude" / "skills" / "add-module" / "SKILL.md").exists()
    assert (target_dir / "scripts" / "run-studio.ps1").exists()
    assert (target_dir / "scripts" / "run-backend.ps1").exists()
    assert (target_dir / "scripts" / "run-frontend.ps1").exists()
    assert (target_dir / "app" / "modules" / "README.md").exists()
    assert (target_dir / "workflows" / "README.md").exists()
    assert (target_dir / "app" / "services" / "config.py").exists()
    assert (target_dir / "app" / "security" / "secrets.yaml").exists()
    assert (target_dir / "app" / "services" / "adapters" / "secrets" / "__init__.py").exists()
    assert (target_dir / "app" / "services" / "routes" / "__init__.py").exists()
    assert not (target_dir / "app" / "services" / "security").exists()
    assert not (target_dir / "app" / "services" / "data").exists()
    modules_readme = (target_dir / "app" / "modules" / "README.md").read_text(encoding="utf-8")
    assert "backend/handler.py" in modules_readme
    assert "events.yaml" in modules_readme
    assert "contracts/reactions.yaml" in modules_readme
    assert "subscriptions.yaml" not in modules_readme
    assert not (target_dir / "workflows" / "HelloWorkflow").exists()


def test_add_command_module_next_steps_use_reactions_contract(capsys) -> None:
    add_command._show_next_steps("modules", "app")

    output = capsys.readouterr().out

    assert "contracts/reactions.yaml" in output
    assert "subscriptions.yaml" not in output


def test_init_command_uses_explicit_directory_when_provided(monkeypatch, tmp_path) -> None:
    target_dir = tmp_path / "my-test-app"
    monkeypatch.setattr("builtins.input", lambda _: "plutus2")

    init_command.run(Namespace(preset="chat", name=None, directory=str(target_dir), starter=False))

    app_json = _load_json(target_dir / "app" / "app.json")
    assert app_json["appName"] == "plutus2"
    assert not (tmp_path / "plutus2").exists()


def test_init_command_starter_scaffold_seeds_entry_workflow(tmp_path) -> None:
    target_dir = tmp_path / "starter-app"

    init_command.run(Namespace(preset="chat", name="starter-app", directory=str(target_dir), starter=True))

    ai_json = _load_json(target_dir / "app" / "config" / "ai.json")
    assert ai_json["chat"]["chat_startup_mode"] == "workflow"
    assert ai_json["workflows"]["entry_point"] == "HelloWorkflow"
    assert "control_plane" not in ai_json
    workflow_dir = target_dir / "workflows" / "HelloWorkflow"
    orchestrator = yaml.safe_load((workflow_dir / "orchestrator.yaml").read_text(encoding="utf-8"))
    structured_outputs = yaml.safe_load((workflow_dir / "structured_outputs.yaml").read_text(encoding="utf-8"))
    assert orchestrator["schema_version"] == "mozaiks.orchestrator.v1"
    assert structured_outputs["schema_version"] == "mozaiks.structured_outputs.v1"


def test_init_command_creates_package_consumer_scaffold(tmp_path) -> None:
    target_dir = tmp_path / "consumer-app"

    init_command.create_scaffold(
        target_dir=target_dir,
        preset="integrated",
        app_name="consumer-app",
        starter=False,
    )

    requirements = (target_dir / "requirements.txt").read_text(encoding="utf-8")
    assert f"mozaiks[gemini]=={init_command._current_mozaiks_version()}" in requirements
    assert "App-specific dependencies" in requirements

    env_example = (target_dir / ".env.example").read_text(encoding="utf-8")
    assert "GEMINI_API_KEY=" in env_example
    assert "LLM_PRIMARY_API_TYPE=google" in env_example
    assert "LLM_PRIMARY_MODEL=gemini-3.8-flash" in env_example
    assert "MONGO_URI=mongodb://localhost:27017/mozaiks" in env_example
    # A Free Tier key runs out partway through a build (mozaiks#1198, batch 7).
    assert "# Builds need a Gemini key from a project with billing enabled" in env_example
    assert "For free quota" not in env_example

    gitignore = (target_dir / ".gitignore").read_text(encoding="utf-8")
    assert ".venv/" in gitignore
    assert ".env" in gitignore
    assert "generated/" in gitignore
    assert "!app/services/**" in gitignore
    assert "app/services/**/*.py[cod]" in gitignore

    readme = (target_dir / "README.md").read_text(encoding="utf-8")
    assert "Standalone Workspace Setup" in readme
    assert "The `.venv` belongs inside this workspace." in readme
    assert "python -m pip install -r requirements.txt" in readme
    assert "Set `MONGO_URI` before running Studio." in readme
    assert "Set `GEMINI_API_KEY` before running real workflows." in readme
    readme_words = " ".join(readme.split())
    assert "Use a key from a project with billing enabled" in readme_words
    assert "runs out of daily requests partway through a build" in readme_words
    assert "For free quota" not in readme_words
    assert "python -m mozaiks studio --dir . --open" in readme
    assert "installed `mozaiks` package" in readme
    assert "Coding Agent Guidance" in readme

    agents_md = (target_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert "Standalone Workspace Setup" in agents_md
    assert "Do not assume a sibling checkout" in agents_md
    assert "app/modules/" in agents_md
    assert "app/provenance.yaml" in agents_md
    assert "app/dashboard/dashboard.yaml" in agents_md
    assert "app/services/" in agents_md
    assert "app/services/adapters/" in agents_md
    assert "app/services/security/" not in agents_md
    assert "app/security/secrets.yaml" in agents_md
    assert "Never store raw API keys" in agents_md
    assert "app/data/contract.json" in agents_md
    assert "workflows/" in agents_md
    assert "Provider-neutral deployment artifacts" in agents_md
    assert "deployment.manifest.json" in agents_md
    assert "Do not copy hosted platform provider adapters" in agents_md

    claude_md = (target_dir / "CLAUDE.md").read_text(encoding="utf-8")
    assert "not the Mozaiks framework source repository" in claude_md
    assert ".claude/rules/" in claude_md
    assert "app/services/integrations/<service>_client.py" in claude_md
    assert "app/services/adapters/<area>/<provider>.py" in claude_md
    assert "app/services/adapters/auth/<provider>.py" in claude_md
    assert "app/provenance.yaml" in claude_md
    assert "app/dashboard/dashboard.yaml" in claude_md
    assert "Secret management contract, names only" in claude_md
    assert "app/services/security/" not in claude_md
    assert "app/security/secrets.yaml" in claude_md
    assert "app/services/data/" not in claude_md
    assert "workflows/<WorkflowName>/" in claude_md
    assert "Provider-neutral deployment artifacts" in claude_md
    assert "deployment.manifest.json" in claude_md
    assert "Do not copy hosted platform provider adapters" in claude_md

    expected_rules = {
        "app-bundle.md",
        "docs.md",
        "frontend.md",
        "modules.md",
        "multi-agent-coordination.md",
        "workflows.md",
    }
    assert expected_rules == {
        path.name for path in (target_dir / ".claude" / "rules").iterdir() if path.is_file()
    }
    modules_rule = (target_dir / ".claude" / "rules" / "modules.md").read_text(encoding="utf-8")
    assert "backend/handler.py" in modules_rule
    assert "service.py" in modules_rule

    expected_skills = {
        "add-branding",
        "add-module",
        "add-page",
        "create-workflow",
        "docs-maintenance",
        "setup",
    }
    assert expected_skills == {
        path.name for path in (target_dir / ".claude" / "skills").iterdir() if path.is_dir()
    }
    setup_skill = (target_dir / ".claude" / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
    assert "workspace-local `.venv`" in setup_skill
    assert "run-studio.ps1" in setup_skill

    backend_script = (target_dir / "scripts" / "run-backend.ps1").read_text(encoding="utf-8")
    assert "mozaiksai.hosts.platform:app" in backend_script
    assert "MOZAIKS_APP_WORKSPACE_PATH" in backend_script
    # Importing mozaiksai never reads a .env (#778); the launcher passes it.
    assert '$uvicornArgs += @("--env-file", $workspaceEnvFile)' in backend_script

    frontend_script = (target_dir / "scripts" / "run-frontend.ps1").read_text(encoding="utf-8")
    assert "resolve_web_shell_root" in frontend_script
    assert "npm --prefix" in frontend_script

    studio_script = (target_dir / "scripts" / "run-studio.ps1").read_text(encoding="utf-8")
    assert '"studio"' in studio_script
    assert '"--dir"' in studio_script


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", ["engine", "chat", "integrated", "full"])
async def test_every_cli_preset_loads_its_declared_auth_and_public_routes(tmp_path, preset):
    target = tmp_path / preset
    init_command.create_scaffold(
        target_dir=target, preset=preset, app_name="Auth acceptance", admin_email="operator@example.invalid",
    )
    loaded = await AppLoader.load(str(target / "app"))
    required = init_command.TIER_PRESETS[preset]["auth"]
    assert _load_json(target / "app/app.json")["authRequired"] is required
    assert (loaded.auth_contract is not None) is required
    routes = _load_json(target / "app/ui/route_manifest.json")["pages"]
    if required:
        assert loaded.auth_contract.auth_required is True
        assert loaded.auth_contract.routes.post_login_default == "/"
        by_path = {route["path"]: route for route in routes}
        for path, component in (
            (loaded.auth_contract.routes.login, "LoginPage"),
            (loaded.auth_contract.routes.callback, "AuthCallbackPage"),
        ):
            assert by_path[path]["component"] == component
            assert by_path[path]["meta"]["requiresAuth"] is False
            assert by_path[path]["meta"]["appShell"] is False
    else:
        assert not (target / "app/config/auth.yaml").exists()
        assert routes == []

