"""Offline test of real task correction against the existing reservation gateway."""
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import httpx
from ag2 import Agent
from ag2.config import OpenAICompletionsConfig
from ag2.middleware.builtin import RetryMiddleware

from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunner
from mozaiksai.core.ports.orchestration import RunStatus
from tests.test_task_reply_correction import _VALID, _WRAPPED, _request


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def dispatch_correction(sdk, endpoint, key, cap, *, model="gpt-5-nano", **options):
    config = OpenAICompletionsConfig(model=model, base_url=endpoint,
        api_key=key, max_completion_tokens=cap, max_retries=0,
        http_client=sdk, streaming=False, **options)
    assert config.max_retries == 0
    worker = Agent("WorkerAgent", "Synthetic module contract worker", config=config,
                   middleware=[RetryMiddleware(max_retries=2)])
    worker._mozaiks_correction_agent = Agent(
        "WorkerAgentCorrection", "Synthetic module contract worker", config=config,
        middleware=[RetryMiddleware(max_retries=2)],
    )
    result = await AG2TaskBatchRunner().run(_request(worker, timeout_seconds=30))
    return result


async def correction_case(label, allowed, replies, expected_arrivals, expected_status):
    fixture, scratch = map(Path, sys.argv[1:])
    meter = load('scripts.journey_provider_meter', fixture / 'journey_provider_meter.py')
    nano = load('nano_reservation', fixture / 'nano_reservation.py')
    journal = scratch / (label + ".jsonl")
    physical = []
    forwards = []

    def read_journal():
        return [json.loads(line) for line in journal.read_text().splitlines()]

    def inert_provider(request):
        assert str(request.url) == meter.UPSTREAM
        seq = len(forwards) + 1
        rows = read_journal()
        assert sum(row["phase"] == "attempt" for row in rows) == seq
        assert (rows[-1]["phase"], rows[-1]["attempt"], rows[-1]["held_nusd"]) == (
            "attempt", seq, nano.PER_ATTEMPT
        )
        body = json.loads(request.content)
        assert body["max_completion_tokens"] == 4096 and not body.get("tools")
        forwards.append(seq)
        return httpx.Response(200, json={
            "id": f"synthetic-{seq}", "object": "chat.completion", "created": 1,
            "model": nano.MODEL, "service_tier": "default",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": replies[seq-1]}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
                      "prompt_tokens_details": {"cached_tokens": 0}},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(inert_provider), trust_env=False) as upstream:
        gate = nano.NanoBudgetGateway(
            limits=meter.Limits(nano.MODEL, 6, nano.OUTPUT, allowed*nano.PER_ATTEMPT/1e9, .05, .005, .40),
            token="synthetic-gateway-key", upstream_key="inert-upstream-key", client=upstream, journal=journal,
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=meter.make_app(gate)),
                                     base_url="http://fixture.invalid", trust_env=False) as gateway:
            async def through_gateway(request):
                assert request.url.host == "fixture.invalid" and request.url.path == "/v1/chat/completions"
                reply = await gateway.post(request.url.path, content=request.content, headers=request.headers)
                physical.append(reply.status_code)
                return httpx.Response(reply.status_code, content=reply.content, headers={"content-type":"application/json"})

            async with httpx.AsyncClient(transport=httpx.MockTransport(through_gateway), trust_env=False) as sdk:
                result = await dispatch_correction(sdk, "http://fixture.invalid/v1",
                                                   "synthetic-gateway-key", nano.OUTPUT)
            assert sdk.is_closed
        assert gateway.is_closed
    assert upstream.is_closed
    assert result.status is expected_status, (result.status, result.close_reason)
    if expected_status is RunStatus.COMPLETED:
        assert result.output == json.loads(_VALID)
    assert physical == expected_arrivals, physical
    assert len(forwards) == physical.count(200) == gate.attempts
    assert [row["phase"] for row in read_journal()] == ["attempt","result"]*len(forwards)
    print(label, "arrivals", len(physical), "statuses", physical, "forwards/holds", len(forwards),
          "task", result.status.value, "close",result.close_reason, flush=True)


async def main():
    await correction_case("two_corrections", 3, [_WRAPPED, _WRAPPED, _VALID],
                          [200, 200, 200], RunStatus.COMPLETED)
    await correction_case("exhausted", 1, [_WRAPPED],
                          [200, 429, 429, 429], RunStatus.FAILED)


if __name__=="__main__":
    asyncio.run(main())
