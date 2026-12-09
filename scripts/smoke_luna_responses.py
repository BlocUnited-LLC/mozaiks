"""Inert Luna compatibility path until a bounded Responses gateway is qualified."""

MODEL = "gpt-6-luna"


def preflight(transport, max_output_tokens):
    if transport is None:
        raise ValueError("No qualified Luna Responses launch route is configured")
    from httpx import MockTransport

    if type(transport) is not MockTransport:
        raise ValueError("Only an inert transport is supported")
    if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 128_000:
        raise ValueError("An explicit Luna output bound is required")


def call_inert_luna(system_message, user_message, *, transport, max_output_tokens, timeout):
    preflight(transport, max_output_tokens)
    import httpx
    from openai import OpenAI

    try:
        with OpenAI(api_key="fixture-only", base_url="https://smoke.invalid/v1",
                    http_client=httpx.Client(transport=transport, trust_env=False)) as client:
            return _call_luna(client, system_message, user_message,
                              max_output_tokens=max_output_tokens, timeout=timeout)
    except Exception as exc:
        if isinstance(exc, ValueError) and str(exc) in _SAFE_RESPONSE_ERRORS:
            raise
        raise RuntimeError("Luna request failed") from None


_SAFE_RESPONSE_ERRORS = {
    "Luna response did not complete", "Unsupported Luna output", "Invalid Luna output",
    "Luna refused the request", "Invalid Luna output text", "Luna returned no text",
}


def _call_luna(client, system_message, user_message, *, max_output_tokens, timeout):
    response = client.with_options(max_retries=0, timeout=timeout).responses.create(
        model=MODEL,
        input=[
            {"role": "system", "content": system_message},
            {"role": "user", "content": user_message},
        ],
        reasoning={"effort": "medium"},
        max_output_tokens=max_output_tokens,
        store=False,
    )
    if (getattr(response, "status", None) != "completed"
            or getattr(response, "error", None) is not None
            or getattr(response, "incomplete_details", None) is not None):
        raise ValueError("Luna response did not complete")
    output = getattr(response, "output", None)
    if not isinstance(output, list):
        raise ValueError("Invalid Luna output")
    text = []
    for item in output:
        kind = getattr(item, "type", None)
        if kind == "reasoning":
            continue
        if (kind != "message" or getattr(item, "role", None) != "assistant"
                or getattr(item, "status", None) != "completed"
                or not isinstance(getattr(item, "content", None), list) or not item.content):
            raise ValueError("Unsupported Luna output")
        for part in item.content:
            if getattr(part, "type", None) == "refusal":
                raise ValueError("Luna refused the request")
            if getattr(part, "type", None) != "output_text" or not isinstance(getattr(part, "text", None), str):
                raise ValueError("Invalid Luna output text")
            text.append(part.text)
    result = "".join(text)
    if not result.strip():
        raise ValueError("Luna returned no text")
    return result
