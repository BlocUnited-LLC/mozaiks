"""Offline acceptance for the Studio Luna Responses route and its single spend allowance."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from scripts import journey_provider_meter as meter
from scripts import journey_responses as wire

OUTPUT = 16
RESERVE = 1_050_000 * 550 + OUTPUT * 825
SETTLED = 8 * 550 + 4 * 825
LOCAL = "fixture-worker-credential"
UPSTREAM = "fixture-upstream-credential"
HEADERS = {"Authorization": f"Bearer {LOCAL}"}


def request_body(**options):
    return {"input": "synthetic prompt", "model": wire.MODEL, "reasoning": {"effort": "medium"},
            "max_output_tokens": OUTPUT, **options}


def completed(text="ok"):
    return {
        "id": "resp_fixture", "object": "response", "created_at": 1, "status": "completed",
        "model": wire.MODEL, "service_tier": "default", "store": False, "error": None, "incomplete_details": None,
        "output": [{"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": text, "annotations": []}]}],
        "tool_usage": {"web_search": {"num_requests": 0}, "image_gen": {"input_tokens": 0, "output_tokens": 0,
                       "total_tokens": 0, "input_tokens_details": {"text_tokens": 0, "image_tokens": 0},
                       "output_tokens_details": {"text_tokens": 0, "image_tokens": 0}}},
        "usage": {"input_tokens": 8, "output_tokens": 4, "total_tokens": 12,
                  "input_tokens_details": {"cached_tokens": 2, "cache_write_tokens": 1},
                  "output_tokens_details": {"reasoning_tokens": 3}},
    }


def events(body):
    start = dict(body, status="in_progress", output=[], usage=None)
    msg = body["output"][0]
    return [
        {"type": "response.created", "response": start},
        {"type": "response.output_item.added", "output_index": 0, "item": dict(msg, status="in_progress", content=[])},
        {"type": "response.content_part.added", "item_id": msg["id"], "output_index": 0, "content_index": 0,
         "part": dict(msg["content"][0], text="")},
        {"type": "response.output_text.delta", "item_id": msg["id"], "output_index": 0, "content_index": 0,
         "delta": msg["content"][0]["text"]},
        {"type": "response.output_text.done", "item_id": msg["id"], "output_index": 0, "content_index": 0,
         "text": msg["content"][0]["text"]},
        {"type": "response.content_part.done", "item_id": msg["id"], "output_index": 0, "content_index": 0,
         "part": msg["content"][0]},
        {"type": "response.output_item.done", "output_index": 0, "item": msg},
        {"type": "response.completed", "response": body},
    ]


def sse(items):
    return "".join(
        f"event: {item['type']}\ndata: {json.dumps({'sequence_number': i, **item})}\n\n"
        for i, item in enumerate(items)
    ).encode()


def rows(journal):
    return [json.loads(line) for line in journal.read_text().splitlines()]


def limits(budget=RESERVE, attempts=4, output_limit=OUTPUT):
    rates, digest = meter.pricing_rates(meter.LUNA_PRICING, wire.MODEL)
    return meter.Limits(wire.MODEL, attempts, output_limit, Decimal(budget) / 10**9,
                        rates["input_per_1m_usd"], rates["cached_input_per_1m_usd"], rates["output_per_1m_usd"],
                        meter.StandardTextCeiling.from_pricing(rates), "responses"), digest


@asynccontextmanager
async def exchange(tmp_path, response, *, budget=RESERVE, output_limit=OUTPUT, lease_expiry_utc=None):
    journal = tmp_path / "attempts.jsonl"
    policy, digest = limits(budget, output_limit=output_limit)
    reserve = 1_050_000 * 550 + output_limit * 825
    grant = meter.authorize_responses(journal, policy, digest)
    received = []

    async def provider(request):
        assert request.url.path == wire.PATH
        assert request.headers["authorization"] == f"Bearer {UPSTREAM}"
        attempt = rows(journal)[-1]
        assert attempt["phase"] == "attempt"
        assert attempt["reserved_max_nusd"] == reserve and attempt["committed_nusd"] <= budget
        received.append(json.loads(request.content))
        if callable(response):
            return await response(request)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as upstream:
        gate = meter.ProviderGateway(limits=policy, token=LOCAL, upstream_key=UPSTREAM,
                                     client=upstream, journal=journal, pricing_sha256=digest, lease_expiry_utc=lease_expiry_utc)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=meter.make_app(gate)),
                                     base_url="http://fixture", headers={**HEADERS, "X-Mozaiks-Journey-Instance": grant}) as worker:
            yield worker, received, journal


@pytest.mark.asyncio
@pytest.mark.parametrize("elapsed", [201, 241])
async def test_generation_deadline_preserves_one_reservation_and_trace(tmp_path, monkeypatch, elapsed):
    # Advance only this test loop's clock, without sleeping for several minutes.
    loop = asyncio.get_running_loop()
    now = loop.time
    delay = 0
    monkeypatch.setattr(loop, "time", lambda: now() + delay)
    monkeypatch.setattr(meter, "time", SimpleNamespace(monotonic=loop.time))

    async def provider(request):
        nonlocal delay
        attempt = rows(journal)[0]
        assert request.headers["X-Client-Request-Id"] == attempt["client_request_id"]
        assert len(bytes.fromhex(attempt["client_request_id"])) == 16
        timeout = request.extensions["timeout"]
        assert 201 < timeout["read"] <= 240 and timeout["connect"] == 10
        delay = elapsed
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return httpx.Response(200, json=completed())

    async with exchange(tmp_path, provider, budget=2 * RESERVE) as (client, received, journal):
        response = await client.post(wire.PATH, json=request_body(), headers={"X-Client-Request-Id": "private"})
        result = rows(journal)[-1]
        if elapsed == 201:
            assert response.status_code == 200 and result["committed_nusd"] == SETTLED
        else:
            assert response.status_code == 502 and result["outcome"] == "unknown"
            assert result["failure_kind"] == "deadline" and result["elapsed_ms"] >= elapsed * 1000
            assert result["status"] is None and result["committed_nusd"] == RESERVE
            assert (await client.post(wire.PATH, json=request_body())).status_code == 429
        assert len(received) == 1 and len(rows(journal)) == 2 and "private" not in journal.read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry", [True, float("nan"), 999, 1240])
async def test_invalid_or_short_lease_does_not_consume_grant(tmp_path, monkeypatch, expiry):
    monkeypatch.setattr(meter, "time", SimpleNamespace(time=lambda: 1000))
    with pytest.raises(ValueError, match="provider lease"):
        async with exchange(tmp_path, None, lease_expiry_utc=expiry):
            pytest.fail("invalid lease was accepted")
    assert not (tmp_path / "attempts.jsonl.claimed").exists()
    assert not (tmp_path / "attempts.jsonl").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("wall", [900, 1100])
async def test_queued_request_must_fit_remaining_lease_before_reserving(tmp_path, monkeypatch, wall):
    started, release = asyncio.Event(), asyncio.Event()
    clock = SimpleNamespace(time=lambda: 1000, monotonic=lambda: 0)
    monkeypatch.setattr(meter, "time", clock)

    async def provider(request):
        started.set()
        await release.wait()
        return httpx.Response(200, json=completed())

    async with exchange(tmp_path, provider, budget=2 * RESERVE, lease_expiry_utc=1300) as (client, received, journal):
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            first = group.create_task(client.post(wire.PATH, json=request_body()))
            await started.wait()
            queued = group.create_task(client.post(wire.PATH, json=request_body()))
            await asyncio.sleep(0)
            assert not queued.done()
            clock.time = lambda: wall
            clock.monotonic = lambda: 61 if wall < 1000 else 10
            release.set()
        assert first.result().status_code == 200 and queued.result().status_code == 429
        assert len(received) == 1 and len(rows(journal)) == 2
        assert rows(journal)[-1]["committed_nusd"] == SETTLED


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_settles_only_a_complete_native_usage_receipt(tmp_path, stream):
    body = completed()
    upstream = httpx.Response(200, content=sse(events(body)) if stream else json.dumps(body).encode())
    async with exchange(tmp_path, upstream, budget=RESERVE + SETTLED - 1) as (client, received, journal):
        result = await client.post(wire.PATH, json=request_body(stream=stream))
        assert result.status_code == 200
        assert received == [request_body(stream=stream, service_tier="default", store=False)]
        result_row = rows(journal)[1]
        assert result_row["usage"] == {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12,
                                       "prompt_tokens_details": {"cached_tokens": 2, "cache_write_tokens": 1},
                                       "completion_tokens_details": {"reasoning_tokens": 3}}
        assert result_row["committed_nusd"] == result_row["charge_ceiling_nusd"] == SETTLED
        assert (await client.post(wire.PATH, json=request_body())).status_code == 429
        assert len(received) == 1 and len(rows(journal)) == 2
        evidence = journal.read_text()
        assert all(value not in evidence for value in ("synthetic prompt", '"ok"', LOCAL, UPSTREAM))


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "value"), [
    ("service_tier", None), ("service_tier", "priority"), ("model", "another-model"),
    ("status", "incomplete"), ("status", "failed"), ("usage", None),
    ("tool_usage.web_search.num_requests", 1), ("tool_usage.image_gen.input_tokens", 1),
    ("tool_usage.image_gen.output_tokens_details", {}), ("tool_usage", {"unpriced": {"units": 0}}),
    ("usage.input_tokens_details", {"cached_tokens": 0}),
    ("usage.input_tokens", True), ("usage.total_tokens", 11), ("usage.output_tokens", -1),
    ("usage.input_tokens_details", {}), ("usage.input_tokens_details.cache_write_tokens", 7),
    ("usage.input_tokens_details.audio_tokens", 1), ("usage.output_tokens_details.audio_tokens", 1),
    ("usage.input_tokens_details.cache_write_tokens_details", {"ttl_30m_tokens": 2, "ttl_12h_tokens": 1}),
    ("usage.output_tokens_details", {}), ("usage.output_tokens_details.reasoning_tokens", 5),
    ("usage.output_tokens_details.reasoning_tokens", "3"), ("output", [{"type": "web_search_call"}]),
    ("output", [{"type": "message", "role": "assistant", "content": []}]),
    ("output", [{"type": "message", "role": "assistant", "status": "in_progress", "content": []}]),
])
async def test_uncertain_nonstream_receipts_keep_the_entire_hold(tmp_path, path, value):
    body = completed()
    target = body
    *parents, field = path.split(".")
    for parent in parents:
        target = target[parent]
    if path == "service_tier" and value is None:
        del target[field]
    else:
        target[field] = value
    async with exchange(tmp_path, httpx.Response(200, json=body)) as (client, received, journal):
        assert (await client.post(wire.PATH, json=request_body())).status_code == 502
        assert (await client.post(wire.PATH, json=request_body())).status_code == 429
        assert len(received) == 1
        result = rows(journal)[1]
        assert result["outcome"] == "unknown" and result["committed_nusd"] == RESERVE


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "missing_terminal", "done_only", "truncated", "duplicate", "after_terminal", "mismatched_id",
    "sequence_gap", "incomplete", "wrong_tier", "failed", "non_json", "early_search", "early_tokens",
    "early_status", "unknown_part", "unknown_event", "incomplete_item", "unfinished_done", "unknown_status",
])
async def test_uncertain_streams_keep_the_entire_hold(tmp_path, failure):
    body = completed()
    frames = events(body)
    if failure == "missing_terminal":
        frames.pop()
    elif failure == "duplicate":
        frames.append(frames[-1])
    elif failure == "after_terminal":
        frames.append(frames[1])
    elif failure == "mismatched_id":
        frames[0]["response"]["id"] = "different"
    elif failure == "sequence_gap":
        frames[1]["sequence_number"] = 8
    elif failure in {"early_search", "early_tokens", "early_status"}:
        snapshot = dict(frames[0]["response"])
        if failure == "early_search":
            snapshot.update(tool_usage={"web_search": {"num_requests": 1}}, output=[{"type": "web_search_call"}])
        elif failure == "early_tokens":
            snapshot["usage"] = {**body["usage"], "input_tokens": 1008, "total_tokens": 1012}
        else:
            snapshot["status"] = "failed"
        frames.insert(1, {"type": "response.in_progress", "response": snapshot})
    elif failure == "unknown_part":
        frames[2]["part"] = {"type": "audio", "text": "fixture"}
    elif failure == "unknown_event":
        frames[3]["type"] = "response.output_text.unsupported"
    elif failure == "incomplete_item":
        frames[1]["item"]["status"] = "incomplete"
    elif failure in {"unfinished_done", "unknown_status"}:
        frames[-2]["item"] = dict(frames[-2]["item"], status="in_progress" if failure == "unfinished_done" else "unknown")
    elif failure in {"failed", "incomplete"}:
        body["status"] = failure
        frames[-1]["type"] = f"response.{failure}"
    elif failure == "wrong_tier":
        body["service_tier"] = "auto"
    data = sse(frames)
    if failure == "truncated":
        data = data.rstrip()
    elif failure == "done_only":
        data = b"data: [DONE]\n\n"
    elif failure == "non_json":
        data = b"data: incomplete\n\n"
    async with exchange(tmp_path, httpx.Response(200, content=data)) as (client, received, journal):
        assert (await client.post(wire.PATH, json=request_body(stream=True))).status_code == 502
        assert (await client.post(wire.PATH, json=request_body(stream=True))).status_code == 429
        assert len(received) == 1 and rows(journal)[1]["committed_nusd"] == RESERVE


@pytest.mark.asyncio
async def test_only_reviewed_local_stateless_calls_are_funded(tmp_path):
    body = completed()
    async with exchange(tmp_path, httpx.Response(200, json=body)) as (client, received, journal):
        for override in [
            {"model": "other"}, {"store": True}, {"background": True}, {"previous_response_id": "resp_old"},
            {"input": [{"type": "item_reference", "id": "old"}]}, {"service_tier": "auto"},
            {"input": [{"role": "user", "content": [{"type": "input_image", "image_url": "file_fixture"}]}]},
            {"tools": [{"type": "web_search"}]}, {"tools": [{"type": "code_interpreter"}]},
            {"tools": [{"type": "mcp"}]}, {"reasoning": {"effort": "high"}}, {"max_output_tokens": OUTPUT + 1},
            {"max_output_tokens": 15},
        ]:
            assert (await client.post(wire.PATH, json=request_body(**override))).status_code == 400
        assert (await client.post("/v1/chat/completions", json=request_body())).status_code == 404
        assert (await client.post(wire.PATH, headers={"Authorization": "Bearer other"}, json=request_body())).status_code == 401
        assert received == [] and rows(journal) == []
        tool = {"type": "function", "name": "read_fixture", "parameters": {"type": "object", "properties": {}}}
        history = [{"role": "user", "content": [{"type": "input_text", "text": "read"}]},
                   {"type": "reasoning", "id": "rs_fixture", "summary": [], "encrypted_content": "fixture"},
                   {"type": "function_call", "name": "read_fixture", "call_id": "call_1", "arguments": "{}"},
                   {"type": "function_call_output", "call_id": "call_1", "output": "fixture result"}]
        schema = {"format": {"type": "json_schema", "name": "Answer", "strict": True, "schema": {"type": "object"}}}
        msg = request_body(input=history, tools=[tool], text=schema, include=["reasoning.encrypted_content"])
        assert (await client.post(wire.PATH, json=msg)).status_code == 200
        assert len(received) == 1


@pytest.mark.asyncio
async def test_token_ceiling_covers_reasoning_and_enforces_each_request_limit(tmp_path):
    # Sixteen hidden reasoning tokens and one visible output exceed the request limit, within the gateway's 32.
    response = completed()
    response["usage"].update(output_tokens=17, total_tokens=25, output_tokens_details={"reasoning_tokens": 16})
    reserved = 1_050_000 * 550 + 32 * 825
    async with exchange(tmp_path, httpx.Response(200, json=response), budget=reserved, output_limit=32) as (client, received, journal):
        assert (await client.post(wire.PATH, json=request_body(max_output_tokens=16))).status_code == 502
        assert len(received) == 1 and rows(journal)[1]["committed_nusd"] == reserved


@pytest.mark.asyncio
async def test_unfunded_first_send_never_leaves_gateway(tmp_path):
    async with exchange(tmp_path, httpx.Response(200, json=completed()), budget=RESERVE - 1) as (client, received, journal):
        assert (await client.post(wire.PATH, json=request_body())).status_code == 429
        assert received == [] and rows(journal) == []


def cli_args(command, journal, budget=RESERVE, *, output_limit=OUTPUT):
    args = [command, "--model", wire.MODEL, "--pricing-file", str(meter.LUNA_PRICING), "--journal", str(journal),
            "--max-attempts", "8", "--max-output-tokens", str(output_limit), "--max-usd", str(Decimal(budget) / 10**9)]
    return args + (["--port", "54123"] if command == "serve" else [])


def launch_cli(monkeypatch, journal, budget, *, output_limit=OUTPUT):
    apps = []
    with monkeypatch.context() as setup:
        setup.setenv("JOURNEY_GATEWAY_TOKEN", LOCAL)
        setup.setenv("JOURNEY_UPSTREAM_OPENAI_API_KEY", UPSTREAM)
        setup.setattr(uvicorn, "run", lambda app, **kw: apps.append(app))
        for command in ("authorize-responses", "serve"):
            setup.setattr(sys, "argv", ["journey_provider_meter", *cli_args(command, journal, budget, output_limit=output_limit)])
            meter.main()
    return apps[0]


@asynccontextmanager
async def loopback(app):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, http="h11", ws="none", lifespan="off", log_config=None,
                                               access_log=False, timeout_graceful_shutdown=3))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 6)


def worker_environment(monkeypatch, url, grant, *, output_limit=OUTPUT):
    from mozaiksai.core.workflow import llm_config

    for key in list(os.environ):
        if (key.lower() in {"http_proxy", "https_proxy", "all_proxy"} or key.startswith((
            "JOURNEY_", "CAPABILITY_LLM_", "LLM_", "OPENAI_", "MOZAIKS_STUDIO_OPENAI_",
        ))):
            monkeypatch.delenv(key)
    for key, value in {
        "MOZAIKS_JOURNEY_ALLOWANCE_ID": grant, "MOZAIKS_JOURNEY_GATEWAY_BASE_URL": url + "/v1", "JOURNEY_GATEWAY_TOKEN": LOCAL,
        "OPENAI_API_KEY": LOCAL, "LLM_PRIMARY_API_TYPE": "openai", "LLM_PRIMARY_API_KEY": LOCAL,
        "LLM_PRIMARY_MODEL": wire.MODEL, "LLM_USE_RESPONSES_API": "true", "LLM_REASONING_EFFORT": "medium",
        "LLM_MAX_TOKENS": str(output_limit), "MOZAIKS_LLM_CONFIG_SKIP_MONGO": "1", "PYTHON_DOTENV_DISABLED": "1",
    }.items():
        monkeypatch.setenv(key, value)
    llm_config.clear_llm_caches()


@pytest.fixture
def only_loopback(monkeypatch):
    from mozaiksai.core.workflow import llm_config

    # The native AG2 SDK and the direct HTTP client may only resolve/connect to the fixture.
    original_lookup, original_connect = socket.getaddrinfo, socket.socket.connect
    attempts = []

    def check(host):
        if host not in {"127.0.0.1", "::1", "localhost", b"127.0.0.1"}:
            attempts.append(host)
            raise AssertionError("unexpected external provider route")

    def lookup(host, *args, **kwargs):
        check(host)
        return original_lookup(host, *args, **kwargs)

    def connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            check(address[0])
        return original_connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", connect)
    yield
    llm_config.clear_llm_caches()
    assert attempts == []


async def factory_agent(monkeypatch, phase):
    from ag2.config import OpenAIResponsesConfig

    from mozaiksai.core.workflow.agents import factory, tools
    from mozaiksai.core.workflow.outputs import structured

    config = {"agents": {"agents": {"Writer": {"name": "Writer", "system_message": "Answer.",
                                               "structured_outputs_required": False}}},
              "context_variables": {"definitions": {}, "agents": {}}}
    monkeypatch.setattr(factory, "workflow_manager", SimpleNamespace(get_config=lambda _: config,
                                                                    get_auto_tool_agents=lambda _: set()))
    monkeypatch.setattr(factory, "get_structured_outputs_for_workflow", lambda _: {})
    monkeypatch.setattr(structured, "get_structured_outputs_for_workflow", lambda _: {})
    monkeypatch.setattr(tools, "load_agent_tool_functions", lambda _: {})
    binding = {"build_registry_id": "fixture", "target_app_id": "fixture", "build_id": phase,
               "phase": phase, "refinement_model": "openai"}
    agents = await factory.create_agents("FixtureFlow", context_variables={"run_build_binding": binding})
    agent = agents["Writer"]
    assert isinstance(agent.config, OpenAIResponsesConfig)
    return agent


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "budget", "sends", "ingress"), [
    (200, RESERVE - 1, 0, 18), (503, RESERVE, 1, 18),
    (200, RESERVE + SETTLED - 1, 1, 10), (200, RESERVE + SETTLED, 2, 2),
])
async def test_bound_build_and_edit_share_one_physical_allowance(
    monkeypatch, tmp_path, only_loopback, status, budget, sends, ingress,
):
    from openai._base_client import BaseClient

    from mozaiksai.core.tokens.guard import TokenUsageGuard

    journal = tmp_path / "pair.jsonl"
    upstream = FastAPI()
    received, arrivals = [], []
    both_workers = asyncio.Event()

    @upstream.post(wire.PATH)
    async def provider(req: Request):
        assert req.headers["authorization"] == f"Bearer {UPSTREAM}"
        body = await req.json()
        latest = rows(journal)[-1]
        received.append((body, latest))
        await asyncio.wait_for(both_workers.wait(), 10)
        return JSONResponse(completed() if status == 200 else {"error": {"message": "fixture busy"}}, status_code=status)

    gate_app = launch_cli(monkeypatch, journal, budget)
    gate = gate_app.routes[0].endpoint.__self__

    @gate_app.middleware("http")
    async def count(request, call_next):
        arrivals.append(request.url.path)
        if len(arrivals) >= 2:
            both_workers.set()
        return await call_next(request)

    wallet = AsyncMock()
    monkeypatch.setattr(TokenUsageGuard, "check_or_raise", wallet)
    monkeypatch.setattr(BaseClient, "_calculate_retry_timeout", lambda *a, **kw: 0)
    try:
        async with loopback(upstream) as origin, loopback(gate_app) as gateway:
            monkeypatch.setattr(meter, "UPSTREAM_ORIGIN", origin)
            worker_environment(monkeypatch, gateway, gate.instance)
            build = await factory_agent(monkeypatch, "genesis")
            edit = await factory_agent(monkeypatch, "refinement")
            answers = await asyncio.gather(build.ask("synthetic build"), edit.ask("synthetic edit"), return_exceptions=True)
            successes = [reply.body for reply in answers if not isinstance(reply, BaseException)]
            assert successes == ["ok"] * (sends if status == 200 else 0), [repr(a) for a in answers]
            assert len(arrivals) == ingress and set(arrivals) == {wire.PATH}
            assert len(received) == sends
            for body, attempt in received:
                assert body["model"] == wire.MODEL and body["reasoning"] == {"effort": "medium"}
                assert body["service_tier"] == "default" and body["store"] is False
                assert attempt["phase"] == "attempt" and attempt["committed_nusd"] <= budget
                assert attempt["reserved_max_nusd"] == RESERVE
            assert wallet.await_count >= 2
        ledger = rows(journal)
        assert len(ledger) == 2 * sends
        if sends:
            assert ledger[-1]["committed_nusd"] == (sends * SETTLED if status == 200 else RESERVE)
    finally:
        await gate.client.aclose()


@pytest.mark.asyncio
async def test_studio_refinement_ask_stream_and_local_tool_turns_share_one_journal(monkeypatch, tmp_path, only_loopback):
    from ag2 import Agent
    from pydantic import BaseModel

    from mozaiksai.control_plane.config import load_control_plane_config
    from mozaiksai.core.adapters.ag2_agent_runner import AG2StructuredAgentRunner
    from mozaiksai.core.adapters.llm_fallback import llm_config_to_ag2_config
    from mozaiksai.core.capabilities.simple_llm import SimpleLLMCapabilityService
    from mozaiksai.core.tokens.guard import TokenUsageGuard
    from mozaiksai.core.tokens.manager import TokenManager
    from mozaiksai.core.usage.context import AuxiliaryUsageContext

    class Answer(BaseModel):
        answer: str

    journal = tmp_path / "studio.jsonl"
    gate_app = launch_cli(monkeypatch, journal, RESERVE + 4 * SETTLED)
    gate = gate_app.routes[0].endpoint.__self__
    upstream, received = FastAPI(), []

    @upstream.post(wire.PATH)
    async def provider(req: Request):
        assert req.headers["authorization"] == f"Bearer {UPSTREAM}" and rows(journal)[-1]["phase"] == "attempt"
        body = await req.json()
        received.append(body)
        reply = completed('{"answer":"ok"}' if body.get("text", {}).get("format", {}).get("type") == "json_schema" else "ok")
        if body.get("tools") and not any(item.get("type") == "function_call_output" for item in body["input"]):
            reply["output"] = [
                {"type": "reasoning", "id": "rs_fixture", "summary": [], "encrypted_content": "opaque-fixture",
                 "content": [{"type": "reasoning_text", "text": "fixture"}]},
                {"type": "function_call", "id": "fc_fixture", "name": "read_fixture", "call_id": "call_fixture",
                 "arguments": "{}", "status": "completed"},
            ]
        if body.get("stream"):
            return Response(content=sse(events(reply)), media_type="text/event-stream")
        return JSONResponse(reply)

    monkeypatch.setattr(TokenUsageGuard, "check_or_raise", AsyncMock())
    monkeypatch.setattr(TokenManager, "emit_usage_delta", AsyncMock())
    try:
        async with loopback(upstream) as origin, loopback(gate_app) as gateway:
            monkeypatch.setattr(meter, "UPSTREAM_ORIGIN", origin)
            worker_environment(monkeypatch, gateway, gate.instance)
            root = Path(__file__).resolve().parents[1] / "factory_app" / "app"
            policy = load_control_plane_config(root).for_refinement_model("openai")
            profile = policy.resolve_capability_llm_config("classifier")
            typed = await AG2StructuredAgentRunner().run(
                agent_name="FixtureClassifier", system_prompt="Classify.", user_prompt="Fixture.",
                llm_config=profile, response_schema=Answer,
                usage_context=AuxiliaryUsageContext(app_id="fixture", user_id="fixture"),
            )
            assert typed.answer == "ok" and received[0]["text"]["format"]["strict"]
            service = SimpleLLMCapabilityService()
            try:
                result = await service.generate_response(prompt="Fixture.", workflows=[], app_id="fixture", user_id="fixture")
                assert result == {"content": "ok", "model": wire.MODEL, "usage": completed()["usage"]}
            finally:
                await service.aclose()
            cfg = llm_config_to_ag2_config({"config_list": [{**profile, "api_key": LOCAL}], "streaming": True})
            reply = await Agent("Reader", prompt="Answer.", config=cfg).ask("Stream fixture.")
            assert reply.body == "ok" and received[-1]["stream"]
            def read_fixture() -> str:
                """Return the local workspace fixture."""
                return "local result"

            config = llm_config_to_ag2_config({"config_list": [{**profile, "api_key": LOCAL}]})
            tool_reply = await Agent("Refiner", config=config, tools=[read_fixture]).ask("Use the local tool.")
            assert tool_reply.body == "ok"
            assert len(received) == 5
            assert any(item.get("type") == "function_call_output" and item["output"] == "local result"
                       for item in received[-1]["input"])
            assert any(item.get("type") == "reasoning" and item.get("encrypted_content") == "opaque-fixture"
                       and item.get("content") == [{"type": "reasoning_text", "text": "fixture"}]
                       for item in received[-1]["input"])
            assert all(b["model"] == wire.MODEL and b["max_output_tokens"] == OUTPUT for b in received)
            assert rows(journal)[-1]["committed_nusd"] == 5 * SETTLED
    finally:
        await gate.client.aclose()


@pytest.mark.asyncio
async def test_worker_rejects_conflicting_routes_models_and_credentials(monkeypatch, only_loopback):
    from mozaiksai.core.adapters.llm_fallback import llm_config_to_ag2_config
    from mozaiksai.core.capabilities.simple_llm import SimpleLLMCapabilityService
    from mozaiksai.core.tokens.guard import TokenUsageGuard

    worker_environment(monkeypatch, "http://127.0.0.1:54123", "a" * 64)
    monkeypatch.setattr(TokenUsageGuard, "check_or_raise", AsyncMock())
    entry = {"api_type": "openai", "model": wire.MODEL, "api_key": LOCAL,
             "use_responses_api": True, "reasoning": {"effort": "medium"}}
    service = SimpleLLMCapabilityService()

    async def direct(config, **overrides):
        return await service.generate_chat_completion(messages=[{"role": "user", "content": "fixture"}],
                                                      app_id="fixture", user_id="fixture", llm_config=config,
                                                      extra_payload=overrides)

    try:
        for change in ({"api_type": "google"}, {"model": "gpt-5-mini"}, {"use_responses_api": False},
                       {"api_key": UPSTREAM}, {"base_url": "http://127.0.0.1:54124/v1"},
                       {"api_base": "http://127.0.0.1:54124/v1"}, {"max_output_tokens": OUTPUT + 1}):
            config = {"config_list": [{**entry, **change}]}
            with pytest.raises(ValueError):
                llm_config_to_ag2_config(config)
            with pytest.raises(ValueError):
                await direct(config)
        config = {"config_list": [entry, entry]}
        with pytest.raises(ValueError):
            llm_config_to_ag2_config(config)
        with pytest.raises(ValueError):
            await direct(config)
        with pytest.raises(ValueError):
            await direct({"config_list": [entry]}, model="gpt-5-mini")
        for key, value in (("MOZAIKS_JOURNEY_ALLOWANCE_ID", ""), ("OPENAI_BASE_URL", "http://127.0.0.1:54124/v1"), ("HTTPS_PROXY", "http://invalid.test"),
                           ("JOURNEY_UPSTREAM_OPENAI_API_KEY", UPSTREAM),
                           ("MOZAIKS_JOURNEY_GATEWAY_BASE_URL", "https://invalid.test/v1")):
            with monkeypatch.context() as changed:
                changed.setenv(key, value)
                with pytest.raises(ValueError):
                    llm_config_to_ag2_config({"config_list": [entry]})
                with pytest.raises(ValueError):
                    await direct({"config_list": [entry]})
    finally:
        await service.aclose()


def test_pricing_and_grant_are_immutable(monkeypatch, tmp_path):
    journal = tmp_path / "grant.jsonl"
    policy, digest = limits()
    assert hashlib.sha256(meter.LUNA_PRICING.read_bytes()).hexdigest() == digest
    rates = json.loads(meter.LUNA_PRICING.read_bytes())
    rates["models"][wire.MODEL]["standard_text_ceiling"]["input_nusd_per_token"] -= 1
    changed = tmp_path / "changed.json"
    changed.write_text(json.dumps(rates))
    with pytest.raises(ValueError, match="reviewed"):
        meter.pricing_rates(changed, wire.MODEL)
    with monkeypatch.context() as m:
        m.setattr(sys, "argv", ["meter", *cli_args("authorize-responses", journal)])
        meter.main()
        with pytest.raises(FileExistsError):
            meter.main()
    for command in ("authorize-responses", "serve"):
        too_small = cli_args(command, tmp_path / "under-minimum.jsonl")
        too_small[too_small.index("--max-output-tokens") + 1] = "15"
        with monkeypatch.context() as m, pytest.raises(ValueError, match="at least 16"):
            m.setattr(sys, "argv", ["meter", *too_small])
            meter.main()
    assert not journal.exists() and not (tmp_path / "under-minimum.jsonl.allowance.json").exists()
    with httpx.Client(trust_env=False) as unused:
        def start(path, selected, price):
            return meter.ProviderGateway(limits=selected, token=LOCAL, upstream_key=UPSTREAM,
                                         client=unused, journal=path, pricing_sha256=price)
        other = tmp_path / "other.jsonl"
        with pytest.raises(ValueError, match="existing allowance"):
            start(other, policy, digest)
        shutil.copyfile(meter._allowance_path(journal), meter._allowance_path(other))
        with pytest.raises(ValueError, match="differ"):
            start(other, policy, digest)
        # CLI-authorized attempt count is eight; all other fields are identical.
        with pytest.raises(ValueError, match="differ"):
            start(journal, policy, digest)
        with pytest.raises(ValueError, match="differ"):
            start(journal, limits(attempts=8)[0], "different-digest")
    assert not journal.exists() and not other.exists()


@pytest.mark.asyncio
async def test_process_loss_after_physical_receive_cannot_refresh_the_grant(monkeypatch, tmp_path, only_loopback):
    journal = tmp_path / "crash.jsonl"
    received, release = asyncio.Event(), asyncio.Event()
    count = 0
    upstream = FastAPI()

    @upstream.post(wire.PATH)
    async def unfinished(request: Request):
        nonlocal count
        assert request.headers["authorization"] == f"Bearer {UPSTREAM}"
        count += 1
        received.set()
        await release.wait()
        return JSONResponse(completed())

    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH", "TMP", "TEMP") if k in os.environ}
    env.update(JOURNEY_GATEWAY_TOKEN=LOCAL, JOURNEY_UPSTREAM_OPENAI_API_KEY=UPSTREAM,
               PYTHON_DOTENV_DISABLED="1", HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    with monkeypatch.context() as setup:
        setup.setattr(sys, "argv", ["meter", *cli_args("authorize-responses", journal)])
        meter.main()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    script = Path(meter.__file__).resolve()
    args = cli_args("serve", journal)
    args[-1] = str(port)
    # Only the child process's upstream destination is replaced, with the fixture's literal loopback address.
    start = ("import sys; sys.path.insert(0,sys.argv.pop(1)); from scripts import journey_provider_meter as m; "
             "m.UPSTREAM_ORIGIN=sys.argv.pop(1); m.main()")
    grant = json.loads(meter._allowance_path(journal).read_text())["grant_id"]
    async with loopback(upstream) as origin, httpx.AsyncClient(headers={**HEADERS, "X-Mozaiks-Journey-Instance": grant}, trust_env=False) as client:
        proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", start, str(script.parents[1]), origin, *args],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        send = None
        try:
            async with asyncio.timeout(20):
                while True:
                    assert proc.poll() is None
                    try:
                        _, writer = await asyncio.open_connection("127.0.0.1", port)
                    except OSError:
                        await asyncio.sleep(0.05)
                        continue
                    writer.close()
                    await writer.wait_closed()
                    break
                send = asyncio.create_task(client.post(f"http://127.0.0.1:{port}{wire.PATH}", json=request_body()))
                await received.wait()
                assert rows(journal)[0]["reserved_max_nusd"] == RESERVE
        finally:
            # Terminate our own gateway with a send in flight, before it can record a terminal receipt.
            if proc.poll() is None:
                proc.kill()
            await asyncio.to_thread(proc.wait, 8)
            release.set()
            if send is not None:
                await asyncio.gather(send, return_exceptions=True)
        evidence = journal.read_bytes()
        assert [row["phase"] for row in rows(journal)] == ["attempt"]
        for rotate in (False, True):
            if rotate:
                journal.rename(tmp_path / "original-evidence.jsonl")
            restart = await asyncio.to_thread(subprocess.run, [sys.executable, "-I", "-B", str(script), *args],
                                              capture_output=True, env=env, timeout=12)
            assert restart.returncode != 0 and b".claimed" in restart.stderr
        assert count == 1 and not journal.exists()
        assert (tmp_path / "original-evidence.jsonl").read_bytes() == evidence


@pytest.mark.asyncio
async def test_responses_reconciliation_labels_the_upper_bound_and_exact_endpoint(tmp_path):
    body = completed()
    body["usage"]["input_tokens_details"]["cache_write_tokens_details"] = {"ttl_30m_tokens": 1, "ttl_12h_tokens": 0}
    async with exchange(tmp_path, httpx.Response(200, json=body)) as (client, _, journal):
        assert (await client.post(wire.PATH, json=request_body())).status_code == 200
    records = rows(journal)
    assert records[1]["usage"]["prompt_tokens_details"]["cache_write_tokens_details"]["ttl_30m_tokens"] == 1
    receipt = {"event_id": "fixture", "app_id": "app", "user_id": "user", "chat_id": "chat", "model_name": wire.MODEL,
               "prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12, "cached_prompt_tokens": 2}
    policy, digest = limits()
    kw = dict(limits=policy, pricing_sha256=digest, app_id="app", user_id="user", chat_ids={"chat"})
    report = meter.summarize_reconciliation(records, [receipt], **kw)
    assert report["complete_estimated_usd"] == SETTLED / 10**9
    assert report["estimate_basis"] == "standard_text_charge_ceiling"
    records[0]["endpoint"] = "/v1/chat/completions"
    assert meter.summarize_reconciliation(records, [receipt], **kw)["complete_estimated_usd"] is None
