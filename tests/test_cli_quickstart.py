import json
from argparse import Namespace

import pytest

from mozaiks_cli.commands import quickstart as quickstart_command
from mozaiks_cli.main import create_parser


def _load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_quickstart_parser_accepts_builder_flags() -> None:
    args = create_parser().parse_args(
        [
            "quickstart",
            "--dir",
            "sample-app",
            "--name",
            "Atlas",
            "--provider",
            "openai",
            "--model",
            "gpt-4.1",
            "--no-browser",
        ]
    )

    assert args.command == "quickstart"
    assert args.directory == "sample-app"
    assert args.name == "Atlas"
    assert args.provider == "openai"
    assert args.model == "gpt-4.1"
    assert args.no_browser is True


def test_quickstart_bootstraps_workspace_and_launches_studio(monkeypatch, tmp_path, capsys) -> None:
    target_dir = tmp_path / "quickstart-app"
    launched = {}

    def fake_launch_studio(*, workspace_root, backend_port, frontend_port, open_browser, build_validator):
        assert build_validator is False
        launched["workspace_root"] = workspace_root
        launched["backend_port"] = backend_port
        launched["frontend_port"] = frontend_port
        launched["open_browser"] = open_browser
        return {
            "backend_url": f"http://localhost:{backend_port}",
            "frontend_url": f"http://localhost:{frontend_port}",
            "studio_url": f"http://localhost:{frontend_port}/apps",
            "frontend_available": True,
        }

    monkeypatch.setattr("mozaiks_cli.commands.onboard.launch_studio", fake_launch_studio)

    quickstart_command.run(
        Namespace(
            directory=str(target_dir),
            preset="chat",
            name="Quickstart Atlas",
            provider="openai",
            model="gpt-4.1",
            backend_port=8010,
            frontend_port=3010,
            no_browser=True,
        )
    )

    captured = capsys.readouterr()
    app_json = _load_json(target_dir / "app" / "app.json")
    ai_json = _load_json(target_dir / "app" / "config" / "ai.json")
    shell_json = _load_json(target_dir / "app" / "config" / "shell.json")

    assert "Quickstart workspace:" in captured.out
    assert "Bootstrapping workspace and opening Studio" in captured.out
    assert app_json["appName"] == "Quickstart Atlas"
    assert "onboarding" not in app_json
    assert ai_json["llm"]["provider"] == "openai"
    assert ai_json["llm"]["model"] == "gpt-4.1"
    assert ai_json["workflows"]["entry_point"] == "ValueEngine"
    assert "control_plane" not in ai_json
    assert "app_context" not in ai_json
    assert shell_json["header"]["actions"]
    assert shell_json["notifications"]["show"] is True
    assert launched["workspace_root"] == target_dir
    assert launched["backend_port"] == 8010
    assert launched["frontend_port"] == 3010
    assert launched["open_browser"] is False



def test_env_warnings_accept_gemini_key_as_default_provider(monkeypatch, capsys) -> None:
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "LLM_PRIMARY_API_KEY", "LLM_PRIMARY_API_TYPE", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "MONGO_URI"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017/mozaiks")

    args = Namespace(provider=None)

    monkeypatch.setenv("GEMINI_API_KEY", "AIza-test-1234")
    quickstart_command._print_environment_warnings(args)
    assert "GEMINI_API_KEY is not set" not in capsys.readouterr().out

    monkeypatch.delenv("GEMINI_API_KEY")
    quickstart_command._print_environment_warnings(args)
    warning_out = capsys.readouterr().out
    assert "GEMINI_API_KEY is not set" in warning_out


@pytest.mark.parametrize("provider,key", [("google", "GOOGLE_API_KEY"), ("google", "LLM_PRIMARY_API_KEY"), ("openai", "OPENAI_API_KEY")])
def test_env_warnings_follow_runtime_provider_and_supported_key_names(monkeypatch, capsys, provider, key) -> None:
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "LLM_PRIMARY_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017/mozaiks")
    monkeypatch.setenv("LLM_PRIMARY_API_TYPE", provider)
    monkeypatch.setenv(key, "test-key")

    # The display preference is separate from runtime environment selection.
    quickstart_command._print_environment_warnings(Namespace(provider="anthropic"))

    assert capsys.readouterr().out == ""


def test_openai_key_does_not_hide_missing_default_gemini_key(monkeypatch, capsys) -> None:
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "LLM_PRIMARY_API_KEY", "LLM_PRIMARY_API_TYPE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017/mozaiks")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    quickstart_command._print_environment_warnings(Namespace(provider=None))

    assert "GEMINI_API_KEY is not set" in capsys.readouterr().out
