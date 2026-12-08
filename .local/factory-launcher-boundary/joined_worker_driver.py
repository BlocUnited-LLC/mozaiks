"""Credentialless runtime integration. No listeners or external HTTP."""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
from ag2 import Agent
from ag2.middleware.builtin import RetryMiddleware

from joined_runtime_profiles import PROFILE, refinement_overlay
from saved_worker_dispatch import dispatch_saved_worker
from test_task_correction_meter import dispatch_correction, load, _VALID, _WRAPPED
from mozaiksai.control_plane.config import ControlPlaneConfig, load_control_plane_config_yaml
from mozaiksai.core.adapters import ag2_agent_runner as runner
from mozaiksai.core.ports.orchestration import RunStatus


async def main(fixture, journal):
    if journal.exists():
        raise ValueError("Expected a new owned journal")
    meter = load("scripts.journey_provider_meter", fixture / "journey_provider_meter.py")
    nano = load("nano_reservation", fixture / "nano_reservation.py")
    key = "factory-inert-fixture"
    policy = load_control_plane_config_yaml(Path.cwd() / "factory_app/app")
    config = ControlPlaneConfig.model_validate(refinement_overlay(policy))
    transcripts = {
        "task_correction": [_WRAPPED, _WRAPPED, _VALID],
        "ScopeProposer": [json.dumps({
            "resolution": "scoped_files", "selected_paths": ["app/ui/Page.jsx"],
            "rationale": "Synthetic scope", "confidence": 1,
            "clarification_question": None, "signals": [],
        })],
        "CodingWorker": [json.dumps({
            "summary": "Synthetic edit", "owned_paths": [], "updated_files": [],
            "validation_strategy": "skip", "validation_commands": [], "start_preview": False,
            "needs_human_review": False, "rationale": "Synthetic rationale",
        })],
        "denied_retry": [],
    }
    route = "task_correction"
    physical = {name: [] for name in transcripts}
    forwarded = {name: 0 for name in transcripts}
    sequence = 0

    def rows():
        return [json.loads(line) for line in journal.read_text().splitlines()]

    def respond(request):
        nonlocal sequence
        assert str(request.url) == meter.UPSTREAM
        persisted = rows()[-1]
        assert persisted["phase"] == "attempt"
        assert persisted["attempt"] == sequence + 1
        assert persisted["held_nusd"] == nano.PER_ATTEMPT
        reply = transcripts[route][forwarded[route]]
        forwarded[route] += 1
        sequence += 1
        return httpx.Response(200, json={
            "id": f"joined-{sequence}", "object": "chat.completion", "created": 1,
            "model": nano.MODEL, "service_tier": "default",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": reply}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
                      "prompt_tokens_details": {"cached_tokens": 0}},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as upstream:
        gate = nano.NanoBudgetGateway(
            limits=meter.Limits(nano.MODEL, 5, nano.OUTPUT, 5*nano.PER_ATTEMPT/1e9, .05, .005, .40),
            token=key, upstream_key="inert", client=upstream, journal=journal,
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=meter.make_app(gate)),
                                     base_url="http://fixture-gateway:8765", trust_env=False) as gateway:
            async def through_gateway(request):
                assert str(request.url) == PROFILE.base_url + "/chat/completions"
                body = json.loads(request.content)
                assert body["max_completion_tokens"] == PROFILE.output_tokens
                assert "max_tokens" not in body and "max_output_tokens" not in body
                response = await gateway.post(request.url.path, content=request.content, headers=request.headers)
                physical[route].append(response.status_code)
                return httpx.Response(response.status_code, content=response.content,
                                      headers={"content-type": "application/json"})

            async with httpx.AsyncClient(transport=httpx.MockTransport(through_gateway), trust_env=False) as sdk:
                def make_agent(*args, config, middleware):
                    assert config.max_retries == 0
                    return Agent(*args, config=config.copy(http_client=sdk), middleware=middleware)

                result = await dispatch_correction(sdk, PROFILE.base_url, key, PROFILE.output_tokens)
                assert result.status is RunStatus.COMPLETED and result.output == json.loads(_VALID)
                with patch.object(runner, "Agent", make_agent), patch.object(
                    runner, "build_ag2_usage_middleware", return_value=RetryMiddleware(max_retries=0)
                ):
                    for route in ("ScopeProposer", "CodingWorker"):
                        assert await dispatch_saved_worker(route, config)
                before_denial = journal.read_bytes()
                route = "denied_retry"
                result = await dispatch_correction(sdk, PROFILE.base_url, key, PROFILE.output_tokens)
                assert result.status is RunStatus.FAILED
                assert journal.read_bytes() == before_denial

    assert physical == {"task_correction": [200, 200, 200], "ScopeProposer": [200],
                        "CodingWorker": [200], "denied_retry": [429, 429, 429]}, physical
    assert forwarded == {"task_correction": 3, "ScopeProposer": 1, "CodingWorker": 1, "denied_retry": 0}
    assert sequence == gate.attempts == 5
    assert [row["phase"] for row in rows()] == ["attempt", "result"] * sequence
    print(json.dumps({"phase": "joined_worker_runtime", "journal_holds": sequence,
                      "arrivals": physical, "inert_forwards": forwarded}))


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(*map(Path, sys.argv[1:])), 45))
