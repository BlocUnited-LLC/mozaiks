import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import openai
import pytest

from scripts import smoke_appplan_persistent_projects as projects
from scripts import smoke_live_conceptual_replan as replan

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("script", [projects, replan])
@pytest.mark.parametrize("args", [
    [],
    ["--max-output-tokens", "256"],
    ["--replay"],
    ["--replay", "--max-output-tokens", "256", "--live"],
    ["--replay", "--max-output-tokens", "256", "--model", "another-model"],
    ["--replay", "--max-output-tokens", "256", "--save-fixture"],
])
def test_cli_rejects_implicit_replay_and_retired_live_options(script, args, monkeypatch, capsys):
    def unexpected_call(*args, **kwargs):
        pytest.fail("CLI validation must finish before opening the replay transport")

    monkeypatch.setattr(script, "plan_replay_transport", unexpected_call)
    monkeypatch.setattr(openai, "OpenAI", unexpected_call)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-must-not-be-used")
    monkeypatch.setenv("DEFAULT_LLM_MODEL", "fixture-obsolete-model")
    monkeypatch.setattr(sys, "argv", [script.__file__, *args])
    with pytest.raises(SystemExit) as error:
        script.main()
    assert error.value.code == 2
    assert "--replay" in capsys.readouterr().err


@pytest.mark.parametrize("script", [projects, replan])
def test_cli_help_distinguishes_replay_from_live_acceptance(script, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", [script.__file__, "--help"])
    with pytest.raises(SystemExit) as result:
        script.main()
    assert result.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Offline fixture replay only." in help_text
    assert "Direct live mode is retired." in help_text
    assert "usage-and-token-display.md" in help_text


@pytest.mark.parametrize(("script", "fixture"), [
    (projects, "appplan_persistent_projects_output.json"),
    (replan, "live_conceptual_replan_output.json"),
])
@pytest.mark.parametrize("as_module", [False, True], ids=["file", "module"])
def test_cli_replays_without_rewriting_the_recorded_plan(script, fixture, as_module):
    capture = FIXTURES / fixture
    before = capture.read_bytes()
    command = ["-m", script.__name__] if as_module else [script.__file__]
    result = subprocess.run(
        [sys.executable, *command, "--replay", "--max-output-tokens", "8192"],
        cwd=FIXTURES.parents[1],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "offline replay" in result.stdout
    assert "PASSED" in result.stdout
    assert capture.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(("script", "timeout", "fixture"), [
    (projects, 120, "appplan_persistent_projects_output.json"),
    (replan, 180, "live_conceptual_replan_output.json"),
])
@pytest.mark.parametrize("case", [
    "complete", "refused", "incomplete", "malformed", "rate_limit", "missing_cap",
    "unbounded", "unsafe_transport", "raw_plan", "fenced", "trailing", "extra_key", "wrong_type",
])
async def test_inert_script_entry(script, timeout, fixture, case, capsys):
    fixture = json.loads((FIXTURES / fixture).read_text())
    plan = fixture["AppBuildPlan"] if script is projects else fixture["appplan_agent"]["plan"]
    calls = []

    def respond(request):
        calls.append(request)
        assert request.method == "POST"
        assert str(request.url) == "https://smoke.invalid/v1/responses"
        assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), timeout)
        body = json.loads(request.content)
        assert set(body) == {"model", "input", "reasoning", "max_output_tokens", "store"}
        assert body["model"] == "gpt-6-luna"
        assert body["reasoning"] == {"effort": "medium"}
        assert body["max_output_tokens"] == 256 and body["store"] is False
        assert [message["role"] for message in body["input"]] == ["system", "user"]
        assert all(message["content"] for message in body["input"])
        if case == "rate_limit":
            return httpx.Response(429, json={"error": {"message": "fixture-private-marker"}},
                                  headers={"retry-after": "0"})
        content = [{"type": "output_text", "text": json.dumps({"AppBuildPlan": plan}), "annotations": []}]
        output = [{"type": "message", "id": "msg_test", "role": "assistant", "status": "completed", "content": content}]
        response = {"object": "response", "id": "resp_test", "created_at": 1, "model": "gpt-6-luna",
                    "status": "completed", "error": None, "incomplete_details": None, "output": output}
        if case == "refused":
            content.append({"type": "refusal", "refusal": "fixture-private-marker"})
        elif case == "incomplete":
            response.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        elif case == "malformed":
            content[0]["text"] = 100
        elif case == "raw_plan":
            content[0]["text"] = json.dumps(plan)
        elif case == "fenced":
            content[0]["text"] = "```json\n" + content[0]["text"] + "\n```"
        elif case == "trailing":
            content[0]["text"] += " fixture-private-marker"
        elif case == "extra_key":
            content[0]["text"] = json.dumps({"AppBuildPlan": plan, "comment": "fixture-private-marker"})
        elif case == "wrong_type":
            content[0]["text"] = json.dumps({"AppBuildPlan": []})
        return httpx.Response(200, json=response)

    kwargs = {"transport": object() if case == "unsafe_transport" else httpx.MockTransport(respond),
              "max_output_tokens": {"missing_cap": None, "unbounded": 128_001}.get(case, 256)}
    result = script.run(**kwargs) if script is projects else await script.run_benchmark(**kwargs)
    assert result == (0 if case == "complete" else 1)
    assert len(calls) == (0 if case in {"missing_cap", "unbounded", "unsafe_transport"} else 1)
    assert "fixture-private-marker" not in capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize(("fault", "failed_check"), [
    ("skipped_workspace", "[12]"),
    ("missing_path", "[13]"),
    ("lookalike_path", "[13]"),
])
async def test_replan_fails_for_incomplete_preservation(fault, failed_check, monkeypatch, capsys):
    fixture = json.loads((FIXTURES / "live_conceptual_replan_output.json").read_text(encoding="utf-8"))
    report = fixture["carry_forward_report"]
    if fault == "skipped_workspace":
        report.update(workspace_available=False, preserved_paths=[], warnings=["workspace unavailable"])
    elif fault == "missing_path":
        report["preserved_paths"].remove("modules/settings/module.yaml")
    else:
        paths = report["preserved_paths"]
        paths[paths.index("modules/settings/module.yaml")] = "modules/settings/archived-module.yaml"
    monkeypatch.setattr(replan, "_run_preservation", AsyncMock(return_value=report))
    transport = replan.plan_replay_transport(fixture["appplan_agent"]["plan"])
    assert await replan.run_benchmark(transport=transport, max_output_tokens=8192) == 1
    assert failed_check in capsys.readouterr().out


@pytest.mark.asyncio
async def test_replan_detects_changed_preserved_contents(tmp_path):
    fixture = json.loads((FIXTURES / "live_conceptual_replan_output.json").read_text(encoding="utf-8"))
    replan._write_crm_workspace(tmp_path)
    (tmp_path / "modules/settings/contracts/events.yaml").write_text("version: 2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected marketplace workspace"):
        await replan._run_preservation(fixture["appplan_agent"]["plan"], tmp_path)
