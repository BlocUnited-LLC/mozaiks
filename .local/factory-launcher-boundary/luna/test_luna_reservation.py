import importlib.util
import json
import os
from decimal import Decimal
from pathlib import Path
import sys
from unittest.mock import patch

import httpx
import pytest
from ag2 import Agent
from ag2.config import OpenAICompletionsConfig

from luna_chat_capture import declared_tool, load_yaml
from saved_worker_dispatch import dispatch_saved_worker
from test_task_correction_meter import dispatch_correction, _VALID, _WRAPPED
from mozaiksai.core.adapters import ag2_agent_runner
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.control_plane.config import ControlPlaneConfig
from ag2.middleware.builtin import RetryMiddleware


def load_meter():
    fixture = Path(os.environ["LUNA_METER_FIXTURE"]) / "journey_provider_meter.py"
    spec = importlib.util.spec_from_file_location("scripts.journey_provider_meter", fixture)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


meter = load_meter()
from luna_reservation import (
    MODEL, OUTPUT, PER_ATTEMPT, PRIOR_RESERVATION, LunaAppReviewBudgetGateway, LunaBudgetGateway,
)

ENDPOINT = "http://capture-only.invalid/v1"
AUTH = {"authorization": "Bearer synthetic-gateway"}
BODY = {"model": MODEL, "max_completion_tokens": OUTPUT, "reasoning_effort": "none",
        "messages": [{"role": "user", "content": "Synthetic Reading List"}]}
USAGE = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
         "prompt_tokens_details": {"cached_tokens": 0}}


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def gateway(tmp_path, client, *, budget=None, evidence=True, carry=PRIOR_RESERVATION, review=False, attempts=6):
    if budget is None:
        budget = PRIOR_RESERVATION + 3 * PER_ATTEMPT
    limit = meter.Limits(MODEL, attempts, OUTPUT, float(Decimal(budget) / 1_000_000_000), .50, .02, .75)
    klass = LunaAppReviewBudgetGateway if review else LunaBudgetGateway
    return klass(limits=limit, client=client, token="synthetic-gateway", upstream_key="inert-only",
                 journal=tmp_path / "campaign.jsonl", carried_nusd=carry, fixture_evidence_reviewed=evidence)


def completion(sequence, *, message=None, reason="stop", usage=USAGE, tier="default"):
    return {"id": f"inert-{sequence}", "object": "chat.completion", "created": 1, "model": MODEL,
            "service_tier": tier, "usage": usage, "choices": [{"index": 0, "finish_reason": reason,
            "message": message or {"role": "assistant", "content": "Synthetic response."}}]}


@pytest.mark.asyncio
async def test_real_ag2_and_appreview_share_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "openai")
    monkeypatch.setenv("LLM_PRIMARY_API_KEY", "synthetic-gateway")
    path = tmp_path / "campaign.jsonl"
    forwards = []

    def inert(request):
        assert str(request.url) == meter.UPSTREAM
        body = json.loads(request.content)
        sequence = len(forwards) + 1
        assert rows(path)[-1]["attempt"] == sequence
        assert rows(path)[-1]["held_nusd"] == PER_ATTEMPT
        assert rows(path)[-1]["carried_nusd"] == PRIOR_RESERVATION
        assert body["service_tier"] == "default"
        forwards.append(body)
        if sequence in (2, 3, 4):
            content = _WRAPPED if sequence < 4 else _VALID
            return httpx.Response(200, json=completion(sequence, message={
                "role": "assistant", "content": content,
            }))
        if sequence == 5:
            assert body["parallel_tool_calls"] is False
            return httpx.Response(200, json=completion(sequence, reason="tool_calls", message={
                "role": "assistant", "content": None, "tool_calls": [{
                    "id": "synthetic-review", "type": "function",
                    "function": {"name": "present_review_summary", "arguments": "{}"},
                }],
            }))
        if sequence == 6:
            assert body["messages"][-1]["tool_call_id"] == "synthetic-review"
        if sequence in (7, 8):
            schema = body["response_format"]["json_schema"]["name"]
            assert ("ScopeProposal" if sequence == 7 else "StructuredCodingEdits") == schema
            payload = (
                {"resolution": "scoped_files", "selected_paths": ["app/ui/Page.jsx"],
                 "rationale": "Synthetic scope", "confidence": 1, "clarification_question": None, "signals": []}
                if sequence == 7 else
                {"summary": "Synthetic edit", "owned_paths": [], "updated_files": [],
                 "validation_strategy": "skip", "validation_commands": [], "start_preview": False,
                 "needs_human_review": False, "rationale": "Synthetic rationale"}
            )
            return httpx.Response(200, json=completion(sequence, message={
                "role": "assistant", "content": json.dumps(payload),
            }))
        return httpx.Response(200, json=completion(sequence))

    async with httpx.AsyncClient(transport=httpx.MockTransport(inert), trust_env=False) as upstream:
        tested = gateway(tmp_path, upstream, review=True, attempts=8)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=meter.make_app(tested)),
                                     base_url=ENDPOINT.removesuffix("/v1"), trust_env=False) as sink:
            async def through_gate(request):
                assert str(request.url) == ENDPOINT + "/chat/completions"
                encoded = json.loads(request.content)
                assert encoded["reasoning_effort"] == "none"
                if encoded["messages"][-1]["role"] == "tool":
                    changed = json.loads(request.content)
                    changed["messages"][-1]["tool_call_id"] = "foreign-review"
                    before = path.read_bytes()
                    rejected = await sink.post(request.url.path, json=changed, headers=AUTH)
                    assert rejected.status_code == 400 and path.read_bytes() == before
                response = await sink.post(request.url.path, content=request.content, headers=request.headers)
                return httpx.Response(response.status_code, content=response.content,
                                      headers={"content-type": "application/json"})

            async with httpx.AsyncClient(transport=httpx.MockTransport(through_gate), trust_env=False) as sdk:
                config = OpenAICompletionsConfig(
                    model=MODEL, base_url=ENDPOINT, api_key="synthetic-gateway", max_completion_tokens=OUTPUT,
                    reasoning_effort="none", max_retries=0, streaming=False, http_client=sdk,
                )
                assert config.max_retries == 0
                async with Agent("DesignDocsAgent", config=config).run("Synthetic evidence supplied") as run:
                    await run.result()
                corrected = await dispatch_correction(
                    sdk, ENDPOINT, "synthetic-gateway", OUTPUT, model=MODEL, reasoning_effort="none",
                )
                assert corrected.status is RunStatus.COMPLETED
                assert corrected.output == json.loads(_VALID)
                tools = [declared_tool(spec) for spec in
                         load_yaml(Path("factory_app/workflows/AppReview/tools.yaml"))["tools"]]
                async with Agent("ReviewAgent", config=config, tools=tools).run("Review fixture") as run:
                    await run.result()
                raw = load_yaml(Path("factory_app/app/config/refinement_policy.yaml"))
                for lane in ("scope", "coding"):
                    raw["llm_profiles"][raw[lane]["llm_profile"]]["llm_config"] = {
                        "api_type": "openai", "model": MODEL, "use_responses_api": False,
                        "reasoning_effort": "none", "base_url": ENDPOINT, "max_completion_tokens": OUTPUT,
                        "max_retries": 0, "retry_count": 0, "schema_validation_retries": 0,
                    }
                policy = ControlPlaneConfig.model_validate(raw)

                def agent(*args, config, middleware):
                    assert config.max_retries == 0
                    return Agent(*args, config=config.copy(http_client=sdk), middleware=middleware)

                with patch.object(ag2_agent_runner, "Agent", agent), patch.object(
                    ag2_agent_runner, "build_ag2_usage_middleware", return_value=RetryMiddleware(max_retries=0)
                ):
                    assert await dispatch_saved_worker("ScopeProposer", policy)
                    assert await dispatch_saved_worker("CodingWorker", policy)
            before = path.read_bytes()
            for _ in range(3):
                refused = await sink.post("/v1/chat/completions", json=BODY, headers=AUTH)
                assert refused.status_code == 429 and path.read_bytes() == before
            assert len(forwards) == 8
            assert [row["phase"] for row in rows(path)] == ["attempt", "result"] * 8
            state = tested.budget_snapshot()
            assert state["settled_nusd"] == 8 * 57_500 and state["held_nusd"] == 0
            print("shared journal: build 1, task correction 3, AppReview 2, edits 2, denied 3, forwarded 8")


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing_usage", "ambiguous_usage", "over_window", "returned_tier",
                                   "pricing_mode", "unknown_field", "hosted_tool", "parallel", "insufficient"])
async def test_refusals_and_unknown_receipt_keep_reservations(tmp_path, fault):
    called = []
    unknown = fault in {"missing_usage", "ambiguous_usage", "over_window", "returned_tier"}
    budget = PRIOR_RESERVATION + PER_ATTEMPT - 1 if fault == "insufficient" else None

    def inert(_):
        called.append(True)
        data = completion(1)
        if fault == "missing_usage":
            del data["usage"]
        if fault == "over_window":
            data["usage"] = {**USAGE, "prompt_tokens": 1_050_001, "total_tokens": 1_050_011}
        if fault == "returned_tier":
            data["service_tier"] = "fast"
        if fault == "ambiguous_usage":
            raw = json.dumps(data).replace('"usage":', '"usage": null, "usage":', 1)
            return httpx.Response(200, content=raw)
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(inert), trust_env=False) as upstream:
        tested = gateway(tmp_path, upstream, budget=budget)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=meter.make_app(tested)),
                                     base_url=ENDPOINT.removesuffix("/v1"), trust_env=False) as sink:
            body = {**BODY, **{
                "pricing_mode": {"service_tier": "auto"},
                "unknown_field": {"prompt_cache_options": {"ttl": "longer"}},
                "hosted_tool": {"tools": [{"type": "web_search"}]},
                "parallel": {"parallel_tool_calls": True},
            }.get(fault, {})}
            response = await sink.post("/v1/chat/completions", json=body, headers=AUTH)
            assert response.status_code == (502 if unknown else 429 if fault == "insufficient" else 400)
            assert len(called) == int(unknown)
            if unknown:
                assert tested.stopped and tested.budget_snapshot()["held_nusd"] == PER_ATTEMPT
                before = tested.journal.read_bytes()
                retry = await sink.post("/v1/chat/completions", json=BODY, headers=AUTH)
                assert retry.status_code == 429 and len(called) == 1
                assert tested.journal.read_bytes() == before
                with pytest.raises(FileExistsError):
                    gateway(tmp_path, upstream)
                assert tested.journal.read_bytes() == before
            else:
                assert not rows(tested.journal)


@pytest.mark.asyncio
async def test_requires_prior_campaign_reserve_and_reviewed_evidence(tmp_path):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("forwarded")),
                                 trust_env=False) as upstream:
        with pytest.raises(ValueError, match="allowance"):
            gateway(tmp_path, upstream, carry=0)
        with pytest.raises(ValueError, match="evidence"):
            gateway(tmp_path, upstream, evidence=False)
        assert not (tmp_path / "campaign.jsonl").exists()
