"""Private inherited channel for the credentialless two-process qualification."""
import asyncio
import base64
import hashlib
import importlib.util
import json
import socket
import sys
from pathlib import Path

import httpx

from mozaiksai.core.usage.context import AuxiliaryUsageContext, resolve_auxiliary_usage_context

spec = importlib.util.spec_from_file_location(
    "scripts.journey_provider_meter", Path(__file__).with_name("journey_provider_meter.py"),
)
meter = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = meter
spec.loader.exec_module(meter)

from luna_reservation import (  # noqa: E402
    LunaAppReviewBudgetGateway, MAX_WIRE_BYTES, MODEL, OUTPUT, PRIOR_RESERVATION,
    _standard_chat, _unique_review_object,
)

MAX_MESSAGES = 11
MAX_FRAME = MAX_WIRE_BYTES * 2
MAX_REQUESTS = 8


def ordinary_envelope(body):
    """One shared, text-only envelope. Existing Luna policy checks price and caps."""
    messages = body.get("messages")
    if (not isinstance(messages, list) or not 1 <= len(messages) <= MAX_MESSAGES
            or not all(isinstance(message, dict) for message in messages)):
        return False
    has_system = messages[0].get("role") == "system"
    history = messages[1:] if has_system else messages
    if not history or len(history) % 2 != 1:
        return False
    if any(item.get("role") != ("user" if index % 2 == 0 else "assistant")
           for index, item in enumerate(history)):
        return False
    base = {key: value for key, value in body.items() if key != "messages"}
    if not _standard_chat({**base, "messages": [messages[0], history[-1]] if has_system else [history[-1]]}):
        return False
    return all(_standard_chat({**base, "messages": [{**message, "role": "user"}]})
               for message in history[:-1])


def revision_usage(context, *, binding, source_chat_id):
    """Use independently resolved server revision identity in the launcher."""
    if (binding.phase != "refinement" or not source_chat_id
            or context.chat_id not in (None, source_chat_id)
            or context.run_build_binding not in (None, binding)):
        raise ValueError("Missing or inconsistent revision identity")
    checked = resolve_auxiliary_usage_context(
        app_id=context.app_id, user_id=context.user_id, context=context,
        target_app_id=binding.target_app_id, run_build_binding=binding,
    )
    return AuxiliaryUsageContext.model_validate({
        **checked.model_dump(mode="python"), "chat_id": source_chat_id, "workflow_name": "AppRefinement",
    })


def write_frame(connection, value):
    blob = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()
    if len(blob) >= MAX_FRAME:
        raise ValueError("Oversized relay frame")
    connection.write(blob + b"\n")
    connection.flush()


def read_frame(connection):
    blob = connection.readline(MAX_FRAME)
    if not blob:
        return None
    if len(blob) >= MAX_FRAME or not blob.endswith(b"\n"):
        raise ValueError("Invalid relay framing")
    return json.loads(blob, object_pairs_hook=_unique_review_object)


def make_packet(campaign, sequence, worker, body):
    return dict(campaign=campaign, sequence=sequence, worker=worker, body=base64.b64encode(body).decode(),
                digest=hashlib.sha256(body).hexdigest())


class RelayGateway(LunaAppReviewBudgetGateway):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.relay_worker = None
        self.relay_sequence = None
        self.relay_digest = None

    def validate_request(self, request):
        if "tools" in request:
            return (
                self.relay_worker is not None
                and (self.relay_worker["workflow"], self.relay_worker["agent"]) == ("AppReview", "ReviewAgent")
                and super().validate_request(request)
            )
        return self._review_state != "awaiting_result" and ordinary_envelope(request)

    def record(self, row):
        super().record({
            **row, "relay_sequence": self.relay_sequence,
            "relay_request_sha256": self.relay_digest,
            **({"inline_revision": self.relay_worker["build"]} if self.relay_worker
               and self.relay_worker["workflow"] == "AppRefinement" and self.relay_worker["chat"] is None else {}),
        })


async def serve(fd, manifest_path, journal):
    config = json.loads(manifest_path.read_bytes())
    approved_workers = config["workers"]
    seen = 0
    fixture_calls = config.get("fixture_calls")
    fixture_index = 0
    inline_manifest = manifest_path.with_name("inline-dispatch.json") if config.get("inline") else None
    request_limit = config.get("request_limit", MAX_REQUESTS)
    if type(request_limit) is not int or not 1 <= request_limit <= 16:
        raise ValueError("Invalid credentialless request limit")

    def inert(request):
        assert str(request.url) == meter.UPSTREAM
        assert request.headers["authorization"] == "Bearer gateway-inert-only"
        rows = [json.loads(line) for line in journal.read_text().splitlines()]
        assert rows[-1]["phase"] == "attempt" and rows[-1]["held_nusd"] > 0
        assert rows[-1]["carried_nusd"] == PRIOR_RESERVATION
        body = json.loads(request.content)
        choices = {"role": "assistant", "content": "{}"}
        reason = "stop"
        if fixture_calls is not None:
            choices["content"] = declared["content"]
        elif "tools" in body and body["messages"][-1]["role"] != "tool":
            choices = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "relay-review", "type": "function",
                "function": {"name": "present_review_summary", "arguments": "{}"},
            }]}
            reason = "tool_calls"
        schema = body.get("response_format", {}).get("json_schema", {}).get("name")
        if fixture_calls is None and schema == "ScopeProposal":
            choices["content"] = json.dumps({
                "resolution":"scoped_files", "selected_paths":["app/ui/Page.jsx"],
                "rationale":"Synthetic scope", "confidence":1, "clarification_question":None, "signals":[],
            })
        elif fixture_calls is None and schema == "StructuredCodingEdits":
            choices["content"] = json.dumps({
                "summary":"Synthetic edit", "owned_paths":[], "updated_files":[],
                "validation_strategy":"skip", "validation_commands":[], "start_preview":False,
                "needs_human_review":False, "rationale":"Synthetic rationale",
            })
        return httpx.Response(200, json={
            "id": "synthetic-" + str(rows[-1]["attempt"]), "object": "chat.completion",
            "created": 1, "model": MODEL, "service_tier": "default",
            "choices": [{"index": 0, "message": choices, "finish_reason": reason}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11,
                      "prompt_tokens_details": {"cached_tokens": 0}},
        })

    with socket.socket(fileno=fd) as channel:
        channel.settimeout(10)
        with channel.makefile("rwb") as connection:
            async with httpx.AsyncClient(transport=httpx.MockTransport(inert), trust_env=False) as upstream:
                gateway = RelayGateway(
                    limits=meter.Limits(MODEL, request_limit, OUTPUT, 10, .50, .02, .75),
                    client=upstream, token="gateway-local", upstream_key="gateway-inert-only",
                    journal=journal, carried_nusd=PRIOR_RESERVATION, fixture_evidence_reviewed=True,
                )
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=meter.make_app(gateway)),
                                             base_url="http://meter.invalid", trust_env=False) as local:
                    for _ in range(32):
                        packet = read_frame(connection)
                        if packet is None:
                            return
                        if (not isinstance(packet, dict)
                                or set(packet) != {"campaign", "sequence", "worker", "body", "digest"}
                                or packet["campaign"] != config["campaign"]
                                or type(packet["sequence"]) is not int or packet["sequence"] != seen + 1):
                            write_frame(connection, {"status": 403})
                            continue
                        if seen >= request_limit:
                            write_frame(connection, {"status": 429, "reason": "relay_request_limit"})
                            continue
                        seen += 1
                        try:
                            raw = base64.b64decode(packet["body"], validate=True)
                            if len(raw) > MAX_WIRE_BYTES:
                                write_frame(connection, {"status": 413})
                                continue
                            parsed = json.loads(raw, object_pairs_hook=_unique_review_object)
                        except (TypeError, ValueError):
                            write_frame(connection, {"status": 400})
                            continue
                        inline = None
                        if inline_manifest is not None and packet["worker"].get("chat") is None and inline_manifest.is_file():
                            inline = json.loads(inline_manifest.read_bytes())
                        worker_allowed = packet["worker"] in approved_workers or (
                            inline is not None and packet["worker"] in inline["workers"]
                        )
                        if (not worker_allowed or not isinstance(parsed, dict)
                                or hashlib.sha256(raw).hexdigest() != packet["digest"]):
                            write_frame(connection, {"status": 403})
                            continue
                        if fixture_calls is not None:
                            if fixture_index >= len(fixture_calls):
                                write_frame(connection, {"status": 409, "reason": "fixture_reply_missing"})
                                continue
                            if (fixture_calls[fixture_index].get("optional")
                                    and fixture_index + 1 < len(fixture_calls)
                                    and packet["worker"]["agent"] == fixture_calls[fixture_index + 1]["agent"]):
                                fixture_index += 1
                            declared = fixture_calls[fixture_index]
                            if declared.get("inline"):
                                if inline is None:
                                    write_frame(connection, {"status": 403, "reason": "inline_dispatch_missing"})
                                    continue
                                declared = {**declared, "content": inline["coding_reply"]} if declared["agent"] == "CodingWorker" else declared
                            schema = parsed.get("response_format", {}).get("json_schema", {}).get("name")
                            if (packet["worker"]["agent"] != declared["agent"] or schema != declared["schema"]):
                                write_frame(connection, {"status": 409, "reason": "fixture_reply_mismatch"})
                                continue
                        gateway.relay_worker = packet["worker"]
                        gateway.relay_sequence = seen
                        gateway.relay_digest = packet["digest"]
                        response = await local.post("/v1/chat/completions", content=raw,
                                                    headers={"Authorization": "Bearer gateway-local"})
                        if fixture_calls is not None and response.status_code == 200:
                            fixture_index += 1
                        reason = None
                        if response.status_code == 400:
                            messages = parsed.get("messages", [])
                            roles = [message.get("role") for message in messages if isinstance(message, dict)]
                            reason = {
                                "code": ("consecutive_user_messages"
                                         if any(left == right == "user" for left, right in zip(roles, roles[1:]))
                                         else "request_outside_admitted_envelope"),
                                "message_count": len(parsed.get("messages", [])),
                                "system_count": sum(m.get("role") == "system" for m in parsed.get("messages", []) if isinstance(m, dict)),
                                "user_count": sum(m.get("role") == "user" for m in parsed.get("messages", []) if isinstance(m, dict)),
                                "output_matches": parsed.get("max_completion_tokens") == OUTPUT,
                                "strict_schema": parsed.get("response_format", {}).get("json_schema", {}).get("strict") is True,
                                "temperature_present": parsed.get("temperature") is not None,
                                "extra_field_count": len(set(parsed) - {"model", "messages", "response_format", "stream", "temperature", "max_completion_tokens", "service_tier", "reasoning_effort"}),
                            }
                        write_frame(connection, {"status": response.status_code, "body": response.json(), "reason": reason})
                    raise RuntimeError("Exhausted qualification relay message limit")


if __name__ == "__main__":
    asyncio.run(serve(int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])))
