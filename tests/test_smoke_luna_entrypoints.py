import json
import subprocess
import sys
from pathlib import Path

import httpx
import openai
import pytest

from scripts import smoke_appplan_persistent_projects as projects
from scripts import smoke_live_conceptual_replan as replan

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("script", [projects, replan])
def test_cli_fails_before_client_construction(script, monkeypatch, capsys):
    def unexpected_client(**_):
        pytest.fail("A blocked CLI must not construct an SDK client")

    monkeypatch.setattr(openai, "OpenAI", unexpected_client)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-must-not-be-used")
    monkeypatch.setenv("DEFAULT_LLM_MODEL", "fixture-obsolete-model")
    monkeypatch.setattr(sys, "argv", [script.__file__])
    assert script.main() == 1
    assert "No qualified Luna Responses launch route" in capsys.readouterr().out


@pytest.mark.parametrize(("script", "fixture"), [
    (projects, "appplan_persistent_projects_output.json"),
    (replan, "live_conceptual_replan_output.json"),
])
def test_module_cli_replays_without_rewriting_the_recorded_plan(script, fixture):
    capture = FIXTURES / fixture
    before = capture.read_bytes()
    result = subprocess.run(
        [sys.executable, "-m", script.__name__, "--replay", "--max-output-tokens", "8192"],
        cwd=FIXTURES.parents[1],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASSED" in result.stdout
    assert capture.read_bytes() == before



@pytest.mark.asyncio
@pytest.mark.parametrize(("script", "timeout", "fixture"), [
    (projects, 120, "appplan_persistent_projects_output.json"),
    (replan, 180, "live_conceptual_replan_output.json"),
])
@pytest.mark.parametrize("case", ["complete", "refused", "incomplete", "malformed", "rate_limit", "missing_cap", "unsafe_transport"])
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
        return httpx.Response(200, json=response)

    kwargs = {"transport": object() if case == "unsafe_transport" else httpx.MockTransport(respond),
              "max_output_tokens": None if case == "missing_cap" else 256}
    result = script.run(**kwargs) if script is projects else await script.run_benchmark(**kwargs)
    assert result == (0 if case == "complete" else 1)
    assert len(calls) == (0 if case in {"missing_cap", "unsafe_transport"} else 1)
    assert "fixture-private-marker" not in capsys.readouterr().out
