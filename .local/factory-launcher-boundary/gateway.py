"""Credentialless service. The provider adapter never opens a network connection."""
import asyncio
import json
from pathlib import Path

import httpx
import uvicorn

from nano_reservation import MODEL, OUTPUT, PER_ATTEMPT, NanoBudgetGateway
from scripts.journey_provider_meter import Limits, UPSTREAM, make_app

TOKEN = "factory-inert-fixture"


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
        gateway = NanoBudgetGateway(limits=limits, client=provider, token=TOKEN,
                                    upstream_key="inert-transport-no-provider", journal=journal)
        app = make_app(gateway)
    except BaseException:
        await provider.aclose()
        raise

    @app.get("/fixture/ready")
    async def ready():
        return {"ready": True, "synthetic_posts": counter, "admitted": gateway.attempts}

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
