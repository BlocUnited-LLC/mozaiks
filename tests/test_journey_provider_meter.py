from __future__ import annotations

import asyncio
import json
import os
import sys
from decimal import Decimal

import httpx
import pytest
from openai import AsyncOpenAI, NotFoundError

from scripts.journey_provider_meter import (
    Limits,
    ProviderGateway,
    StandardTextCeiling,
    main,
    make_app,
    pricing_rates,
    reconcile_attempts,
)

MODEL = "gpt-4o-mini-2024-07-18"
USAGE = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
         "prompt_tokens_details": {"cached_tokens": 20}}


def limits(*, attempts=2, budget=1.0):
    return Limits(MODEL, attempts, 100, budget, 0.15, 0.075, 0.60, StandardTextCeiling(100, 150, 600))


def body(**changes):
    return {"model": MODEL, "max_completion_tokens": 100,
            "messages": [{"role": "user", "content": "SYNTHETIC_PRIVATE_PROMPT"}], **changes}


def event_records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.asyncio
async def test_gateway_forwards_only_approved_call_and_records_no_secrets(tmp_path):
    async def upstream(request):
        assert str(request.url) == "https://api.openai.com/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer UPSTREAM_SECRET"
        payload = json.loads(request.content)
        assert payload["messages"][0]["content"] == "SYNTHETIC_PRIVATE_PROMPT"
        assert payload["service_tier"] == "default" and payload["store"] is False
        return httpx.Response(200, json={"model": MODEL, "service_tier": "default", "usage": USAGE, "choices": [{"message": {"content": "PRIVATE_RESPONSE"}}]})

    journal = tmp_path / "usage.jsonl"
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        gateway = ProviderGateway(limits=limits(attempts=1), token="LOCAL_SECRET", upstream_key="UPSTREAM_SECRET",
                                  client=provider, journal=journal)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gateway)), base_url="http://test") as caller:
            request = body(tools=[{"type": "function", "function": {
                "name": "lookup", "parameters": {"type": "object", "properties": {}}, "strict": True,
            }}], response_format={"type": "json_object"})
            result = await caller.post("/v1/chat/completions", json=request, headers={"authorization": "Bearer LOCAL_SECRET"})
            denied = await caller.post("/v1/chat/completions", json=body(), headers={"authorization": "Bearer LOCAL_SECRET"})
    assert result.status_code == 200 and denied.status_code == 429
    records = event_records(journal)
    assert [row["phase"] for row in records] == ["attempt", "result"]
    assert records[-1]["usage"] == USAGE
    assert records[-1]["estimated_usd"] == pytest.approx(0.0000195)
    text = journal.read_text(encoding="utf-8")
    assert all(secret not in text for secret in ("UPSTREAM_SECRET", "LOCAL_SECRET", "SYNTHETIC_PRIVATE_PROMPT", "PRIVATE_RESPONSE"))


@pytest.mark.asyncio
async def test_actual_openai_sdk_uses_gateway_without_retries(tmp_path):
    calls = []
    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={
            "id": "chatcmpl_synthetic", "object": "chat.completion", "created": 1,
            "model": MODEL, "service_tier": "default", "usage": USAGE,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        })
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        gateway = ProviderGateway(limits=limits(), token="local", upstream_key="upstream", client=provider,
                                  journal=tmp_path / "journal")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gateway))) as local_http:
            sdk = AsyncOpenAI(api_key="local", base_url="http://gateway/v1", http_client=local_http, max_retries=0)
            response = await sdk.chat.completions.create(
                model=MODEL, messages=[{"role": "user", "content": "synthetic"}], max_completion_tokens=100,
            )
    assert response.usage.prompt_tokens == 100
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_actual_openai_sdk_reads_buffered_stream(tmp_path):
    calls = []
    def upstream(request):
        calls.append(request)
        content = (
            f'data: {{"id":"synthetic","object":"chat.completion.chunk","created":1,"model":"{MODEL}",'
            '"service_tier":"default","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}\n\n'
            f'data: {json.dumps({"id": "synthetic", "object": "chat.completion.chunk", "created": 1, "model": MODEL, "choices": [], "usage": USAGE})}\n\n'
            'data: [DONE]\n\n'
        )
        return httpx.Response(200, content=content, headers={"content-type": "text/event-stream"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        gateway = ProviderGateway(limits=limits(), token="local", upstream_key="upstream", client=provider,
                                  journal=tmp_path / "journal")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gateway))) as local_http:
            sdk = AsyncOpenAI(api_key="local", base_url="http://gateway/v1", http_client=local_http, max_retries=0)
            stream = await sdk.chat.completions.create(
                model=MODEL, messages=[{"role": "user", "content": "synthetic"}], max_completion_tokens=100,
                stream=True,
            )
            chunks = [chunk async for chunk in stream]
    assert len(calls) == 1 and chunks[0].choices[0].delta.content == "ok"
    assert chunks[-1].usage.prompt_tokens == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"stream": "true"}, {"model": "other"}, {"n": 2}, {"n": True}, {"max_completion_tokens": 101},
    {"max_tokens": 100},
    {"max_completion_tokens": None}, {"tools": [{"type": "web_search"}]},
    {"service_tier": "priority"}, {"modalities": ["audio"]}, {"audio": {}}, {"new_chargeable_feature": True}, {"store": True},
    {"tools": [{"type": "function", "function": {"name": "synthetic"}, "prompt_cache_breakpoint": {}}]},
    {"messages": [{"role": "user", "content": [{"type": "text", "text": "x", "prompt_cache_breakpoint": {}}]}]},
    {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://invalid"}}]}]},
])
async def test_unsupported_requests_do_not_reach_upstream(tmp_path, changes):
    calls = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: calls.append(request))) as provider:
        gateway = ProviderGateway(limits=limits(), token="local", upstream_key="upstream", client=provider,
                                  journal=tmp_path / "journal")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gateway)), base_url="http://test") as caller:
            result = await caller.post("/v1/chat/completions", json=body(**changes), headers={"authorization": "Bearer local"})
    assert result.status_code == 400 and not calls
    assert (tmp_path / "journal").read_text(encoding="utf-8") == ""


@pytest.mark.asyncio
async def test_chat_profile_refuses_luna_responses_without_fallback(tmp_path):
    received = []
    journal = tmp_path / "journal"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: received.append(request))) as provider:
        gateway = ProviderGateway(limits=limits(), token="local", upstream_key="upstream", client=provider, journal=journal)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gateway))) as caller:
            sdk = AsyncOpenAI(api_key="local", base_url="http://gateway/v1", http_client=caller, max_retries=2)
            with pytest.raises(NotFoundError):
                await sdk.responses.create(model="gpt-6-luna", input="synthetic", max_output_tokens=16)
    assert not received and not event_records(journal)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "missing_usage", "http_error", "network", "timeout", "wrong_model", "overflow", "out_of_profile", "missing_tier", "priority",
])
async def test_unknown_provider_outcome_closes_gate(tmp_path, failure):
    calls = []
    def upstream(request):
        calls.append(request)
        if failure == "network":
            raise httpx.ConnectError("sensitive exception")
        if failure == "timeout":
            raise httpx.ReadTimeout("sensitive exception")
        if failure == "out_of_profile":
            return httpx.Response(200, json={"model": MODEL, "service_tier": "default", "usage": {
                **USAGE, "prompt_tokens": 101, "total_tokens": 111,
            }})
        if failure == "overflow":
            return httpx.Response(200, json={"model": MODEL, "service_tier": "default", "usage": {
                **USAGE, "prompt_tokens": 10**400, "total_tokens": 10**400 + USAGE["completion_tokens"],
            }})
        return httpx.Response(500 if failure == "http_error" else 200, json={
            **({} if failure == "missing_tier" else {"service_tier": "priority" if failure == "priority" else "default"}),
            "model": "wrong" if failure == "wrong_model" else MODEL,
            "usage": {} if failure == "missing_usage" else USAGE,
        })
    journal = tmp_path / "journal"
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        gateway = ProviderGateway(limits=limits(), token="local", upstream_key="upstream", client=provider, journal=journal)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gateway)), base_url="http://test") as caller:
            first = await caller.post("/v1/chat/completions", json=body(), headers={"authorization": "Bearer local"})
            second = await caller.post("/v1/chat/completions", json=body(), headers={"authorization": "Bearer local"})
    assert first.status_code == 502 and second.status_code == 429 and len(calls) == 1
    result = event_records(journal)[-1]
    assert result["outcome"] == "unknown" and result["committed_nusd"] == gateway.reserve_nusd
    assert result["failure_kind"] == {"network": "transport_error", "timeout": "transport_timeout"}.get(failure, "unverified_response")
    assert "sensitive exception" not in journal.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_worker_disconnected_after_dispatch_keeps_receipt_and_blocks_retry(tmp_path, monkeypatch):
    from fastapi import Request

    sent = []

    async def disconnected(request):
        return bool(sent) and request.headers["x-worker"] == "original"

    async def upstream(request):
        sent.append(request)
        return httpx.Response(200, json={"model": MODEL, "service_tier": "default", "usage": USAGE})

    monkeypatch.setattr(Request, "is_disconnected", disconnected)
    journal = tmp_path / "journal"
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        gate = ProviderGateway(limits=limits(), token="local", upstream_key="upstream", client=provider, journal=journal)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gate)), base_url="http://test") as caller:
            for worker, status in (("original", 499), ("retry", 429)):
                response = await caller.post("/v1/chat/completions", json=body(),
                                             headers={"authorization": "Bearer local", "x-worker": worker})
                assert response.status_code == status
    _, receipt = event_records(journal)
    assert len(sent) == 1 and receipt["outcome"] == "completed" and receipt["usage"] == USAGE
    assert gate.stopped and gate.committed_nusd == receipt["charge_ceiling_nusd"] < gate.reserve_nusd


@pytest.mark.asyncio
async def test_parallel_calls_are_queued_and_attempts_remain_bounded(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def upstream(request):
        calls.append(request)
        started.set()
        await release.wait()
        return httpx.Response(200, json={"model": MODEL, "service_tier": "default", "usage": USAGE})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        gateway = ProviderGateway(limits=limits(), token="local", upstream_key="upstream", client=provider,
                                  journal=tmp_path / "journal")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gateway)), base_url="http://test") as caller:
            first = asyncio.create_task(caller.post("/v1/chat/completions", json=body(), headers={"authorization": "Bearer local"}))
            await started.wait()
            parallel = asyncio.create_task(caller.post("/v1/chat/completions", json=body(), headers={"authorization": "Bearer local"}))
            await asyncio.sleep(0)
            assert not parallel.done() and len(calls) == 1
            release.set()
            assert (await first).status_code == 200
            assert (await parallel).status_code == 200
            later = await caller.post("/v1/chat/completions", json=body(), headers={"authorization": "Bearer local"})
    assert later.status_code == 429 and len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("upstream_status", "budget_nusd", "expected_calls"), [
    (200, 75_000, 1),   # An edit cannot reuse the capacity already consumed by the build.
    (503, 75_000, 1),   # The provider may have charged the failed send.
    (200, 96_000, 2),   # A settled build leaves exactly one complete reservation for an edit.
])
async def test_build_and_edit_share_one_presend_reservation(tmp_path, upstream_status, budget_nusd, expected_calls):
    journal = tmp_path / "journal"
    entered, release = asyncio.Event(), asyncio.Event()
    received = []

    async def upstream(request):
        row = event_records(journal)[-1]
        received.append(json.loads(request.content)["messages"][0]["content"])
        assert row["phase"] == "attempt"
        assert row["reserved_max_nusd"] == 75_000
        assert row["committed_nusd"] == 75_000 + (len(received) - 1) * 21_000
        assert row["committed_nusd"] <= row["budget_nusd"] == budget_nusd
        assert json.loads(request.content)["service_tier"] == "default"
        entered.set()
        await release.wait()
        return httpx.Response(upstream_status, json={"model": MODEL, "service_tier": "default", "usage": USAGE})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        gateway = ProviderGateway(limits=limits(attempts=8, budget=Decimal(budget_nusd) / 1_000_000_000), token="local",
                                  upstream_key="upstream", client=provider, journal=journal)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gateway)), base_url="http://test") as client:
            async def post(phase):
                return await client.post("/v1/chat/completions", json=body(messages=[{"role": "user", "content": phase}]),
                                         headers={"authorization": "Bearer local"})

            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                build = tasks.create_task(post("build"))
                await entered.wait()
                edit = tasks.create_task(post("edit"))
                while gateway.pending < 2:
                    await asyncio.sleep(0)
                release.set()
            assert build.result().status_code == (200 if upstream_status == 200 else 502)
            assert edit.result().status_code == (200 if expected_calls == 2 else 429)
            assert (await post("retry")).status_code == 429
    assert received == ["build", "edit"][:expected_calls]
    result = event_records(journal)[-1]
    assert result["committed_nusd"] == (expected_calls * 21_000 if upstream_status == 200 else 75_000)


@pytest.mark.asyncio
async def test_first_call_cannot_round_an_insufficient_budget_up_to_one_reservation(tmp_path):
    journal = tmp_path / "journal"
    received = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: received.append(request))) as provider:
        gateway = ProviderGateway(limits=limits(budget=Decimal("0.00007499999999999999999")), token="local",
                                  upstream_key="upstream", client=provider, journal=journal)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gateway)), base_url="http://test") as client:
            response = await client.post("/v1/chat/completions", json=body(), headers={"authorization": "Bearer local"})
    assert response.status_code == 429 and not received
    assert event_records(journal) == []


@pytest.mark.parametrize(("ceiling", "error"), [
    ({}, "reviewed standard_text_ceiling"),
    ({"standard_text_ceiling": {"input_nusd_per_token": 150, "output_nusd_per_token": 600}}, "below"),
    ({"standard_text_ceiling": {"input_nusd_per_token": True, "output_nusd_per_token": 600}}, "positive integer"),
])
def test_serve_refuses_an_unqualified_model_before_starting_the_gateway(tmp_path, monkeypatch, ceiling, error):
    prices, journal = tmp_path / "prices.json", tmp_path / "journal"
    prices.write_text(json.dumps({"models": {MODEL: {
        "provider": "openai", "mode": "chat", "input_per_1m_usd": 0.15,
        "cached_input_per_1m_usd": 0.075, "output_per_1m_usd": 0.60, "max_input_tokens": 100, **ceiling,
    }}}).replace("0.15", "0.1500000000000000001"))
    monkeypatch.setattr(sys, "argv", ["meter", "serve", "--port", "9999", "--max-attempts", "5",
                        "--max-output-tokens", "100", "--max-usd", "1", "--model", MODEL,
                        "--pricing-file", str(prices), "--journal", str(journal)])
    with pytest.raises(ValueError, match=error):
        main()
    assert not journal.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "valid", "missing_usage", "missing_done", "wrong_model", "after_usage", "choices_with_usage", "missing_tier", "priority",
])
async def test_streaming_requires_terminal_usage_and_done(tmp_path, mode):
    calls = []
    def upstream(request):
        calls.append(request)
        assert json.loads(request.content)["stream_options"] == {"include_usage": True}
        chunk = {"model": "wrong" if mode == "wrong_model" else MODEL, "choices": [{"delta": {"content": "PRIVATE"}}]}
        if mode != "missing_tier":
            chunk["service_tier"] = "default"
        usage = {"model": MODEL, "usage": USAGE, "choices": chunk["choices"] if mode == "choices_with_usage" else []}
        if mode == "priority":
            usage["service_tier"] = "priority"
        parts = [f"data: {json.dumps(chunk)}\n\n"]
        if mode != "missing_usage":
            parts.append(f"data: {json.dumps(usage)}\n\n")
        if mode == "after_usage":
            parts.append(f"data: {json.dumps(chunk)}\n\n")
        if mode != "missing_done":
            parts.append("data: [DONE]\n\n")
        return httpx.Response(200, content="".join(parts), headers={"content-type": "text/event-stream"})
    journal = tmp_path / "journal"
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        gateway = ProviderGateway(limits=limits(), token="local", upstream_key="upstream", client=provider, journal=journal)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gateway)), base_url="http://test") as caller:
            first = await caller.post("/v1/chat/completions", json=body(stream=True), headers={"authorization": "Bearer local"})
            if mode != "valid":
                second = await caller.post("/v1/chat/completions", json=body(stream=True), headers={"authorization": "Bearer local"})
                assert second.status_code == 429
    assert first.status_code == (200 if mode == "valid" else 502)
    assert len(calls) == 1 and "PRIVATE" not in journal.read_text(encoding="utf-8")
    if mode != "valid":
        assert event_records(journal)[-1]["committed_nusd"] == 75_000
    if mode in {"missing_done", "after_usage", "choices_with_usage", "missing_tier"}:
        assert event_records(journal)[-1]["partial_usage"]["prompt_tokens"] == 100


@pytest.mark.asyncio
@pytest.mark.parametrize(("fail_on", "expected_sends"), [(1, 0), (2, 1)])
async def test_failed_journal_sync_keeps_the_reservation_and_stops_sends(tmp_path, monkeypatch, fail_on, expected_sends):
    syncs = 0
    fsync = os.fsync

    def sync(fd):
        nonlocal syncs
        syncs += 1
        if syncs == fail_on:
            raise OSError("synthetic journal write failure")
        fsync(fd)

    received = []
    def upstream(request):
        received.append(request)
        return httpx.Response(200, json={"model": MODEL, "service_tier": "default", "usage": USAGE})

    monkeypatch.setattr(os, "fsync", sync)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        gateway = ProviderGateway(limits=limits(), token="local", upstream_key="upstream", client=provider,
                                  journal=tmp_path / "journal")
        app = httpx.ASGITransport(app=make_app(gateway), raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=app, base_url="http://test") as client:
            headers = {"authorization": "Bearer local"}
            assert (await client.post("/v1/chat/completions", json=body(), headers=headers)).status_code == 500
            assert (await client.post("/v1/chat/completions", json=body(), headers=headers)).status_code == 429
    assert len(received) == expected_sends and gateway.committed_nusd == 75_000


@pytest.mark.asyncio
async def test_cancelled_provider_attempt_is_journaled_unknown_and_gate_stops(tmp_path):
    started = asyncio.Event()
    async def upstream(request):
        started.set()
        await asyncio.Event().wait()
    journal = tmp_path / "journal"
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        gateway = ProviderGateway(limits=limits(), token="local", upstream_key="upstream", client=provider, journal=journal)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(gateway)), base_url="http://test") as caller:
            task = asyncio.create_task(caller.post("/v1/chat/completions", json=body(), headers={"authorization": "Bearer local"}))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert (await caller.post("/v1/chat/completions", json=body(), headers={"authorization": "Bearer local"})).status_code == 429
    result = event_records(journal)[-1]
    assert result["outcome"] == "unknown" and result["failure_kind"] == "cancelled"
    assert result["committed_nusd"] == gateway.reserve_nusd


def test_reconciliation_refuses_missing_extra_ambiguous_and_unknown():
    attempt = {"phase": "attempt", "attempt": 1, "model": MODEL}
    result = {"phase": "result", "attempt": 1, "model": MODEL, "outcome": "completed", "usage": USAGE}
    receipt = {"event_id": "one", "app_id": "app", "user_id": "user", "chat_id": "chat",
               "model_name": MODEL, "prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
               "cached_prompt_tokens": 20}
    scope = {"app_id": "app", "user_id": "user", "chat_ids": {"chat"}}
    assert reconcile_attempts([attempt, result], [receipt], **scope)["reconciled"]
    assert not reconcile_attempts([], [], **scope)["reconciled"]
    assert not reconcile_attempts([attempt], [], **scope)["reconciled"]
    assert not reconcile_attempts([result, attempt], [receipt], **scope)["reconciled"]
    assert not reconcile_attempts([attempt, result], [], **scope)["reconciled"]
    assert not reconcile_attempts([attempt, result], [receipt, receipt], **scope)["reconciled"]
    assert not reconcile_attempts([attempt, result], [{**receipt, "user_id": "wrong"}], **scope)["reconciled"]
    auxiliary = {**receipt, "chat_id": None, "execution_kind": "auxiliary"}
    assert not reconcile_attempts([attempt, result], [auxiliary], **scope)["reconciled"]
    assert reconcile_attempts([attempt, result], [auxiliary], **scope, allow_isolated_chatless_auxiliary=True)["reconciled"]
    chatless_scope = {**scope, "chat_ids": set(), "allow_isolated_chatless_auxiliary": True}
    assert reconcile_attempts([attempt, result], [auxiliary], **chatless_scope)["reconciled"]
    assert not reconcile_attempts([attempt, result], [receipt], **chatless_scope)["reconciled"]
    assert not reconcile_attempts([attempt, result], [{**auxiliary, "execution_kind": "workflow"}],
                                  **scope, allow_isolated_chatless_auxiliary=True)["reconciled"]
    other_attempt, other_result = {**attempt, "attempt": 2}, {**result, "attempt": 2}
    assert not reconcile_attempts([attempt, result, other_attempt, other_result], [receipt, {**receipt, "event_id": "two"}], **scope)["reconciled"]


def test_journal_must_be_created_exclusively(tmp_path):
    path = tmp_path / "journal"
    path.write_text("previous evidence", encoding="utf-8")
    with pytest.raises(FileExistsError):
        ProviderGateway(limits=limits(), token="local", upstream_key="upstream", client=httpx.AsyncClient(), journal=path)
    assert path.read_text(encoding="utf-8") == "previous evidence"


@pytest.mark.parametrize("mode", ["complete", "unknown", "killed", "invalid"])
def test_reconcile_cli_reports_known_subtotal_and_never_guesses_unknown(
    tmp_path, monkeypatch, capsys, mode,
):
    pricing = tmp_path / "prices.json"
    pricing.write_text(json.dumps({"models": {MODEL: {
        "provider": "openai", "mode": "chat", "input_per_1m_usd": 0.15,
        "cached_input_per_1m_usd": 0.075, "output_per_1m_usd": 0.60,
    }}}), encoding="utf-8")
    _, price_hash = pricing_rates(pricing, MODEL)
    records = [{"phase": "attempt", "attempt": 1, "model": MODEL, "pricing_sha256": price_hash},
               {"phase": "result", "attempt": 1, "model": MODEL, "outcome": "completed", "usage": USAGE}]
    if mode in {"unknown", "killed"}:
        records.append({"phase": "attempt", "attempt": 2, "model": MODEL, "pricing_sha256": price_hash})
        if mode == "unknown":
            records.append({"phase": "result", "attempt": 2, "model": MODEL, "outcome": "unknown"})
    elif mode == "invalid":
        records.append({"phase": "result", "attempt": 1, "model": MODEL, "outcome": "completed", "usage": USAGE})
    journal = tmp_path / "journal.jsonl"
    journal.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"events": [{"event_id": "one", "app_id": "app", "user_id": "user",
        "chat_id": "chat", "workflow_name": "DesignDocs", "model_name": MODEL,
        "prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110, "cached_prompt_tokens": 20}]}),
        encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["journey_provider_meter", "reconcile", "--model", MODEL,
        "--pricing-file", str(pricing), "--journal", str(journal), "--ledger", str(ledger),
        "--app-id", "app", "--user-id", "user", "--chat-id", "chat"])
    with pytest.raises(SystemExit) as result:
        main()
    report = json.loads(capsys.readouterr().out)
    assert result.value.code == (0 if mode == "complete" else 1)
    assert report["pricing_sha256"] == price_hash
    assert report["known_estimated_usd"] == (None if mode == "invalid" else pytest.approx(0.0000195))
    assert report["complete_estimated_usd"] == (pytest.approx(0.0000195) if mode == "complete" else None)
    assert report["receipt_stage_observations"]["DesignDocs"]["cached_prompt_tokens"] == 20
