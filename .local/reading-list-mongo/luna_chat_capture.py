"""Inert AG2 request assertion from the verified Reading List handoff."""
import json

ENDPOINT = "http://capture-only.invalid/v1"
CAP = 4096


def assert_envelope(request):
    assert request.method == "POST" and str(request.url) == ENDPOINT + "/chat/completions"
    body = json.loads(request.content)
    assert body["model"] == "gpt-6-luna"
    assert body["reasoning_effort"] == "none"
    assert body["max_completion_tokens"] == CAP
    assert {"max_tokens", "max_output_tokens", "previous_response_id", "background"}.isdisjoint(body)
    assert body.get("stream", False) is False
    assert body.get("service_tier", "default") == "default"
    assert body.get("n", 1) == 1
    assert all(tool["type"] == "function" for tool in body.get("tools", []))
    return body
