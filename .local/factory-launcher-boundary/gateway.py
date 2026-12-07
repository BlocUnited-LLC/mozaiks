"""Credentialless service. The provider adapter never opens a network connection."""
import asyncio
from collections import Counter
import hmac
import json
from pathlib import Path

import httpx
import uvicorn

from nano_reservation import MODEL, OUTPUT, PER_ATTEMPT, NanoBudgetGateway
from starlette.requests import Request
from scripts.journey_provider_meter import Limits, UPSTREAM, make_app

TOKEN = "factory-inert-fixture"


COUNTER_KEYS = (
    "arrived", "auth_or_endpoint", "output_bound", "unexpected_tools", "unexpected_fields",
    "unaffordable_or_stopped", "other_refusal",
)


def refusal_category(status, parsed, authenticated):
    if not authenticated or status in (401, 404, 405):
        return "auth_or_endpoint"
    if status == 429:
        return "unaffordable_or_stopped"
    if status != 400 or not isinstance(parsed, dict):
        return "other_refusal"
    max_output = parsed.get("max_completion_tokens", parsed.get("max_tokens"))
    if (type(max_output) is not int or max_output != OUTPUT
            or "max_completion_tokens" not in parsed or "max_tokens" in parsed):
        return "output_bound"
    if parsed.get("tools") or parsed.get("tool_choice") is not None:
        return "unexpected_tools"
    return "unexpected_fields"


class ObservedGateway(NanoBudgetGateway):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.counters = Counter(dict.fromkeys(COUNTER_KEYS, 0))

    async def dispatch(self, request: Request):
        self.counters["arrived"] += 1
        captured = bytearray()
        capture_limit = 128 * 1024

        async def receive():
            message = await request.receive()
            if message["type"] == "http.request" and len(captured) <= capture_limit:
                chunk = message.get("body", b"")
                captured.extend(chunk[:capture_limit + 1 - len(captured)])
            return message

        response = await super().dispatch(Request(request.scope, receive))
        if response.status_code >= 400:
            try:
                parsed = json.loads(captured) if response.status_code == 400 and len(captured) <= capture_limit else None
            except (ValueError, UnicodeDecodeError):
                parsed = None
            auth = hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {self.token}")
            self.counters[refusal_category(response.status_code, parsed, auth)] += 1
        return response


def fixture_reply(payload):
    schema = payload.get("response_format", {}).get("json_schema", {}).get("schema", {})
    fields = schema.get("properties", {})
    if set(fields) == {"agent_message", "outcome"} and set(fields["outcome"].get("enum", [])) == {
        "needs_input", "ready"
    }:
        return {"agent_message": "I have enough detail to plan the reading list.", "outcome": "ready"}
    if not schema:
        return {}
    raise ValueError("unexpected structured fixture contract")


async def build_service(journal):
    counter = 0

    def inert(request):
        nonlocal counter
        if request.method != "POST" or str(request.url) != UPSTREAM:
            raise RuntimeError("unexpected inert transport request")
        counter += 1
        return httpx.Response(200, json={
            "id": "synthetic-completion", "object": "chat.completion", "created": 1,
            "model": MODEL, "service_tier": "default",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(fixture_reply(json.loads(request.content)))}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
                      "prompt_tokens_details": {"cached_tokens": 0}},
        })

    provider = httpx.AsyncClient(transport=httpx.MockTransport(inert),
                                 trust_env=False, follow_redirects=False)
    try:
        limits = Limits(MODEL, 2, OUTPUT, float(f"{PER_ATTEMPT / 1e9:.9f}"), .05, .005, .40)
        gateway = ObservedGateway(limits=limits, client=provider, token=TOKEN,
                                    upstream_key="inert-transport-no-provider", journal=journal)
        app = make_app(gateway)
    except BaseException:
        await provider.aclose()
        raise

    @app.get("/fixture/ready")
    async def ready(diagnostics: bool = False):
        result = {"ready": True, "synthetic_posts": counter, "admitted": gateway.attempts}
        if diagnostics:
            result["counters"] = dict(gateway.counters)
        return result

    @app.middleware("http")
    async def count_wrong_endpoint(request, call_next):
        response = await call_next(request)
        if request.method == "POST" and request.url.path != "/v1/chat/completions":
            gateway.counters["arrived"] += 1
            gateway.counters["auth_or_endpoint"] += 1
        return response

    return app, provider


async def main():
    state = Path("/tmp/factory-inert-gateway")
    state.mkdir(mode=0o700, exist_ok=False)
    app, provider = await build_service(state / "meter.jsonl")
    try:
        server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=8765,
                                              access_log=False, log_level="critical"))
        await server.serve()
        rows = [json.loads(line) for line in (state / "meter.jsonl").read_text().splitlines()]
        print(json.dumps({"admitted": sum(row.get("phase") == "attempt" for row in rows)}))
    finally:
        await provider.aclose()


if __name__ == "__main__":
    asyncio.run(main())
