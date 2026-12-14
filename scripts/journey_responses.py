"""Standard-text wire contract for the isolated Luna Responses journey gateway."""

from __future__ import annotations

import json
from typing import Any

MODEL = "gpt-6-luna"
PATH = "/v1/responses"
MIN_OUTPUT_TOKENS = 16
REQUEST_FIELDS = {
    "model", "input", "instructions", "max_output_tokens", "reasoning", "stream", "store",
    "service_tier", "include", "tools", "tool_choice", "max_tool_calls", "parallel_tool_calls", "text",
}


def _text_input(value: Any) -> bool:
    if isinstance(value, str):
        return True
    return isinstance(value, list) and bool(value) and all(
        isinstance(part, dict) and part.keys() == {"type", "text"}
        and part["type"] == "input_text" and isinstance(part["text"], str)
        for part in value
    )


def _input_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    kind = item.get("type", "message")
    if kind == "message":
        return (item.keys() <= {"type", "role", "content"} and item.get("role") in ("developer", "system", "user", "assistant")
                and _text_input(item.get("content")))
    if kind == "function_call":
        return (item.keys() <= {"type", "name", "arguments", "call_id", "id", "status"}
                and all(isinstance(item.get(field), str) for field in ("name", "arguments", "call_id")))
    if kind == "function_call_output":
        return (item.keys() <= {"type", "call_id", "output", "id", "status"}
                and isinstance(item.get("call_id"), str) and _text_input(item.get("output")))
    if kind == "reasoning":
        summary = item.get("summary")
        content = item.get("content", [])
        return (item.keys() <= {"type", "id", "encrypted_content", "summary", "status", "content"}
                and isinstance(content, list) and all(
                    isinstance(part, dict) and part.keys() == {"type", "text"} and _part(part, "reasoning_text")
                    for part in content)
                and isinstance(item.get("id"), str) and isinstance(item.get("encrypted_content"), str)
                and bool(item["encrypted_content"]) and isinstance(summary, list) and all(
                    isinstance(part, dict) and part.keys() == {"type", "text"}
                    and part["type"] == "summary_text" and isinstance(part["text"], str) for part in summary))
    return False


def _text_format(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict) or value.keys() != {"format"}:
        return False
    fmt = value["format"]
    if fmt in ({"type": "text"}, {"type": "json_object"}):
        return True
    return (isinstance(fmt, dict) and fmt.keys() <= {"type", "name", "description", "schema", "strict"}
            and fmt.get("type") == "json_schema" and fmt.get("strict") is True
            and isinstance(fmt.get("name"), str) and isinstance(fmt.get("schema"), dict))


def accepts(payload: dict, output_limit: int) -> bool:
    if (payload.keys() - REQUEST_FIELDS or payload.get("model") != MODEL
            or payload.get("reasoning") != {"effort": "medium"} or payload.get("store", False) is not False
            or payload.get("service_tier", "default") != "default" or type(payload.get("stream", False)) is not bool
            or type(payload.get("max_output_tokens")) is not int or not MIN_OUTPUT_TOKENS <= payload["max_output_tokens"] <= output_limit
            or type(payload.get("parallel_tool_calls", True)) is not bool
            or payload.get("include", []) not in ([], ["reasoning.encrypted_content"])
            or (payload.get("instructions") is not None and not isinstance(payload["instructions"], str))
            or not _text_format(payload.get("text"))):
        return False
    if "max_tool_calls" in payload and (type(payload["max_tool_calls"]) is not int or payload["max_tool_calls"] < 1):
        return False
    items = payload.get("input")
    if not isinstance(items, str) and not (isinstance(items, list) and items and all(_input_item(item) for item in items)):
        return False
    tools = payload.get("tools", [])
    if not isinstance(tools, list) or any(
        not isinstance(tool, dict) or tool.keys() - {"type", "name", "description", "parameters", "strict"}
        or tool.get("type") != "function" or not isinstance(tool.get("name"), str)
        or not isinstance(tool.get("parameters"), dict) for tool in tools
    ):
        return False
    choice = payload.get("tool_choice", "auto")
    return (choice in ("auto", "none", "required") or
            (isinstance(choice, dict) and choice.keys() == {"type", "name"} and choice["type"] == "function"
             and any(tool["name"] == choice["name"] for tool in tools)))


def _counts(response: dict) -> dict[str, int]:
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return {}
    counts = {key: usage.get(key) for key in ("input_tokens", "output_tokens", "total_tokens")}
    inputs = usage.get("input_tokens_details")
    if isinstance(inputs, dict):
        counts["cached_tokens"] = inputs.get("cached_tokens")
        if "cache_write_tokens" in inputs:
            counts["cache_write_tokens"] = inputs["cache_write_tokens"]
    outputs = usage.get("output_tokens_details")
    if isinstance(outputs, dict):
        counts["reasoning_tokens"] = outputs.get("reasoning_tokens")
    return {key: value for key, value in counts.items() if type(value) is int and 0 <= value < 2**63}


def _standard_output(items: Any, *, terminal: bool) -> bool:
    if not isinstance(items, list):
        return False
    for item in items:
        if not isinstance(item, dict) or item.get("type") not in ("message", "function_call", "reasoning"):
            return False
        statuses = ("completed",) if terminal else ("in_progress", "completed")
        if "status" in item and item["status"] not in statuses:
            return False
        if item["type"] == "message":
            if item.get("status") not in statuses or item.get("role") != "assistant":
                return False
            parts = item.get("content")
            if not isinstance(parts, list) or any(
                not _part(part, "output_text", "refusal") for part in parts
            ):
                return False
    return True


def _zero_tool_usage(tools: Any) -> bool:
    if tools is None:
        return True
    if not isinstance(tools, dict) or tools.keys() - {"web_search", "image_gen"}:
        return False
    if "web_search" in tools:
        web = tools["web_search"]
        if not isinstance(web, dict) or set(web) != {"num_requests"} or type(web["num_requests"]) is not int or web["num_requests"] != 0:
            return False
    if "image_gen" in tools:
        image = tools["image_gen"]
        required = {"input_tokens", "output_tokens", "total_tokens", "input_tokens_details"}
        optional = {"output_tokens_details", "cached_tokens_details", "cached_tokens"}
        if not isinstance(image, dict) or not required <= image.keys() <= required | optional:
            return False
        for key, value in image.items():
            if key.endswith("_details"):
                fields = {"cached_text_tokens", "cached_image_tokens"} if key == "cached_tokens_details" else {"text_tokens", "image_tokens"}
                if not isinstance(value, dict) or set(value) != fields:
                    return False
                if any(type(count) is not int or count != 0 for count in value.values()):
                    return False
            elif type(value) is not int or value != 0:
                return False
    return True


def _part(part: Any, *kinds: str) -> bool:
    if not isinstance(part, dict) or part.get("type") not in kinds:
        return False
    field = "refusal" if part["type"] == "refusal" else "text"
    return isinstance(part.get(field), str)


def _standard_snapshot(response: Any, *, terminal: bool) -> bool:
    if not isinstance(response, dict):
        return False
    tier = response.get("service_tier")
    return (response.get("object") == "response" and response.get("model") == MODEL
            and isinstance(response.get("id"), str) and bool(response["id"])
            and response.get("status") == ("completed" if terminal else "in_progress")
            and (tier == "default" if terminal else tier in (None, "default"))
            and response.get("error") is None and response.get("incomplete_details") is None
            and response.get("background", False) is False and response.get("store", False) is False
            and _zero_tool_usage(response.get("tool_usage")) and _standard_output(response.get("output"), terminal=terminal)
            and (terminal or response.get("usage") is None))


_STREAM_FIELDS = {
    "response.output_text.delta": "delta", "response.output_text.done": "text",
    "response.refusal.delta": "delta", "response.refusal.done": "refusal",
    "response.function_call_arguments.delta": "delta", "response.function_call_arguments.done": "arguments",
    "response.reasoning_text.delta": "delta", "response.reasoning_text.done": "text",
    "response.reasoning_summary_text.delta": "delta", "response.reasoning_summary_text.done": "text",
}


def _standard_stream_item(event: dict, kind: str) -> bool:
    if "response" in event or "usage" in event or "tool_usage" in event or event.get("status") == "incomplete":
        return False
    if kind in {"response.output_item.added", "response.output_item.done"}:
        return _standard_output([event.get("item")], terminal=kind == "response.output_item.done")
    if kind in {"response.content_part.added", "response.content_part.done"}:
        return _part(event.get("part"), "output_text", "refusal", "reasoning_text")
    if kind in {"response.reasoning_summary_part.added", "response.reasoning_summary_part.done"}:
        return _part(event.get("part"), "summary_text")
    field = _STREAM_FIELDS.get(kind)
    return field is not None and isinstance(event.get(field), str)


def _terminal(response: Any) -> tuple[dict | None, dict[str, int]]:
    if not isinstance(response, dict):
        return None, {}
    counts = _counts(response)
    required = {"input_tokens", "output_tokens", "total_tokens", "cached_tokens", "cache_write_tokens", "reasoning_tokens"}
    if not _standard_snapshot(response, terminal=True) or not required <= counts.keys():
        return None, counts
    prompt, output, cached = counts["input_tokens"], counts["output_tokens"], counts["cached_tokens"]
    usage = response["usage"]
    details = usage["input_tokens_details"]
    if (usage.keys() - {"input_tokens", "input_tokens_details", "output_tokens", "output_tokens_details", "total_tokens"}
            or details.keys() - {"cached_tokens", "cache_write_tokens", "cache_write_tokens_details"}
            or usage["output_tokens_details"].keys() - {"reasoning_tokens"}):
        return None, counts
    if (counts["total_tokens"] != prompt + output or counts["reasoning_tokens"] > output
            or cached + counts["cache_write_tokens"] > prompt):
        return None, counts
    input_details: dict[str, Any] = {"cached_tokens": cached, "cache_write_tokens": counts["cache_write_tokens"]}
    if "cache_write_tokens_details" in details:
        writes = details["cache_write_tokens_details"]
        if (not isinstance(writes, dict) or set(writes) != {"ttl_30m_tokens", "ttl_12h_tokens"}
                or any(type(amount) is not int or amount < 0 for amount in writes.values())
                or sum(writes.values()) != counts.get("cache_write_tokens")):
            return None, counts
        input_details["cache_write_tokens_details"] = writes
    return {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output,
            "prompt_tokens_details": input_details,
            "completion_tokens_details": {"reasoning_tokens": counts["reasoning_tokens"]}}, counts


def receipt(body: bytes, *, stream: bool) -> tuple[dict | None, dict[str, int]]:
    if not stream:
        return _terminal(json.loads(body))
    response_id = None
    previous_sequence = None
    terminal = None
    partial: dict[str, int] = {}
    done = False
    # SSE dispatches an event on a blank line. An unterminated last frame is incomplete.
    frames = body.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n").split("\n\n")
    if frames[-1].strip():
        return None, partial
    for frame in frames[:-1]:
        data = []
        name = None
        for line in frame.split("\n"):
            field, _, value = line.partition(":")
            if field == "data":
                data.append(value.removeprefix(" "))
            elif field == "event":
                name = value.removeprefix(" ")
        if not data:
            continue
        raw = "\n".join(data)
        if raw == "[DONE]" and terminal is not None and not done:
            done = True
            continue
        if terminal is not None or done or raw == "[DONE]":
            return None, partial
        event = json.loads(raw)
        if not isinstance(event, dict):
            return None, partial
        if "tool_usage" in event or "usage" in event:
            return None, partial
        kind, seq = event.get("type"), event.get("sequence_number")
        if (not isinstance(kind, str) or name not in (None, kind) or type(seq) is not int or seq < 0
                or (previous_sequence is not None and seq != previous_sequence + 1)):
            return None, partial
        previous_sequence = seq
        resp = event.get("response")
        if response_id is None and kind != "response.created":
            return None, partial
        if kind in {"response.created", "response.in_progress"}:
            if not _standard_snapshot(resp, terminal=False):
                return None, _counts(resp) if isinstance(resp, dict) else partial
            if kind == "response.created":
                if response_id is not None:
                    return None, partial
                response_id = resp["id"]
            elif resp["id"] != response_id:
                return None, partial
        elif kind == "response.completed":
            if not isinstance(resp, dict) or resp.get("id") != response_id:
                return None, partial
            terminal, partial = _terminal(resp)
            if terminal is None:
                return None, partial
        elif not _standard_stream_item(event, kind):
            return None, _counts(resp) if isinstance(resp, dict) else partial
    return terminal, partial
