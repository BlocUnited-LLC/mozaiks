"""Test-only Luna profile for the existing Chat Completions ledger.

The reservation covers full context, including provider-added inputs. Rate sources:
https://developers.openai.com/api/docs/models/gpt-6-luna
https://developers.openai.com/api/docs/guides/prompt-caching
"""
from __future__ import annotations

import asyncio
from decimal import Decimal
import hashlib
import json
import re
import os

from fastapi.responses import JSONResponse
from scripts.journey_provider_meter import ProviderGateway, usage_tuple


MODEL = "gpt-6-luna"
# The published context window bounds all tokens used by one inference. We
# reserve its full size as uncached input, plus output again conservatively.
CONTEXT = 1_050_000
# Secondary wire-size guard, never used as a token conversion or for pricing.
MAX_WIRE_BYTES = 128 * 1024
OUTPUT = 4096
# Standard global, full long-context band, including every input token
# potentially billed as a 12h cache write. Units: integer nanodollars.
INPUT_RATE, CACHED_RATE, OUTPUT_RATE = 500, 20, 750
CAMPAIGN_CEILING = 10_000_000_000
PRIOR_RESERVATION = 743_500_800
MAX_ATTEMPTS = 128
PER_ATTEMPT = CONTEXT * INPUT_RATE + OUTPUT * OUTPUT_RATE
RATE_SOURCE = "https://developers.openai.com/api/docs/models/gpt-6-luna"


def _standard_chat(body):
    # The shared meter has already validated and normalized JSON. Permit only
    # this campaign's one non-streaming, text-only Chat Completions operation.
    if set(body) - {"model", "messages", "response_format", "stream", "temperature",
                    "max_completion_tokens", "service_tier", "reasoning_effort"}:
        return False
    if (body.get("model") != MODEL or body.get("reasoning_effort") != "none" or type(body.get("max_completion_tokens")) is not int
            or body["max_completion_tokens"] != OUTPUT or body.get("stream", False) is not False
            or body.get("service_tier", "default") != "default" or body.get("temperature") is not None):
        return False
    messages = body.get("messages")
    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        return False
    if [m.get("role") for m in messages] not in (["user"], ["system", "user"]):
        return False
    for message in messages:
        if set(message) != {"role", "content"}:
            return False
        content = message["content"]
        if not isinstance(content, str) and not (
            isinstance(content, list) and content and all(
                isinstance(p, dict) and set(p) == {"type", "text"} and p["type"] == "text"
                and isinstance(p["text"], str) for p in content
            )
        ):
            return False
    if "response_format" in body:
        fmt = body["response_format"]
        if not isinstance(fmt, dict) or set(fmt) != {"type", "json_schema"} or fmt["type"] != "json_schema":
            return False
        schema = fmt["json_schema"]
        if (not isinstance(schema, dict) or set(schema) - {"name", "description", "schema", "strict"}
                or schema.get("strict") is not True or not isinstance(schema.get("name"), str)
                or not isinstance(schema.get("schema"), dict)):
            return False
    return True


class LunaBudgetGateway(ProviderGateway):
    """Preserve ProviderGateway's validation, serial forwarding, and usage journal."""

    def __init__(self, *, limits, client, carried_nusd, fixture_evidence_reviewed, **kwargs):
        if ((limits.model, limits.output_tokens) != (MODEL, OUTPUT)
                or not 1 <= limits.attempts <= MAX_ATTEMPTS
                or (limits.input_per_million, limits.cached_per_million, limits.output_per_million)
                != (0.50, 0.02, 0.75) or client.follow_redirects or client.trust_env):
            raise ValueError("Luna requires pinned limits and a direct non-redirecting transport")
        amount = Decimal(str(limits.budget_usd)) * 1_000_000_000
        if (not amount.is_finite() or amount != amount.to_integral_value()
                or type(carried_nusd) is not int or not PRIOR_RESERVATION <= carried_nusd <= amount <= CAMPAIGN_CEILING
                or fixture_evidence_reviewed is not True):
            raise ValueError("Campaign allowance or reviewed fixture evidence is invalid")
        self._carried = carried_nusd
        self._budget = int(amount) - carried_nusd
        self._held = self._settled = 0
        self._completed = None
        self._admission = asyncio.Lock()
        super().__init__(limits=limits, client=client, **kwargs)
        # The carrier must already own a durable campaign directory. Sync the
        # new journal name here; later file fsyncs persist each reservation.
        directory = os.open(self.journal.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def budget_snapshot(self):
        return {"carried_nusd": self._carried, "budget_nusd": self._budget, "per_attempt_nusd": PER_ATTEMPT,
                "settled_nusd": self._settled, "held_nusd": self._held,
                "available_nusd": self._budget - self._settled - self._held,
                "attempts": self.attempts, "stopped": self.stopped}

    def record(self, row):
        if row["phase"] == "attempt":
            # The parent's next operation is the upstream POST. Persist the
            # reservation before that operation, and fail closed on journal I/O.
            self._held = PER_ATTEMPT
            super().record({**row, **self.budget_snapshot(), "reservation_nusd": PER_ATTEMPT,
                            "service_tier_requested": "default", "price_source": RATE_SOURCE,
                            "input_window_tokens": CONTEXT, "rates_nusd_per_token": {
                                "input": INPUT_RATE, "cached_input": CACHED_RATE, "output": OUTPUT_RATE,
                            }})
        elif row["outcome"] == "completed":
            # The base meter parses usage; inspect the returned tier and envelope
            # before durably releasing the reservation for its next caller.
            self._completed = row
        else:
            super().record({**row, **self.budget_snapshot()})

    def validate_request(self, request):
        return _standard_chat(request)

    def validate_provider_message(self, request, choice):
        if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
            return False
        message = choice["message"]
        return (message.get("role") == "assistant" and not message.get("tool_calls")
                and choice.get("finish_reason") in {"stop", "length"}
                and isinstance(message.get("content"), str))

    async def forward(self, body, *, stream):
        request = json.loads(body)
        if stream:
            return JSONResponse({"error": "unsupported Luna request"}, status_code=400)
        # Omitting this field means "auto" in the API, which can inherit project pricing.
        request["service_tier"] = "default"
        tool_flag = request.pop("parallel_tool_calls", False)
        if tool_flag is not False:
            return JSONResponse({"error": "parallel tool calls are unsupported"}, status_code=400)
        encoded = json.dumps({**request, **({"parallel_tool_calls": False} if request.get("tools") else {})},
                             separators=(",", ":")).encode()
        if len(encoded) > MAX_WIRE_BYTES:
            return JSONResponse({"error": "Luna request exceeds its wire-size limit"}, status_code=413)
        async with self._admission:
            if not self.validate_request(request):
                return JSONResponse({"error": "unsupported Luna request"}, status_code=400)
            if self.stopped or self.attempts >= self.limits.attempts or self._budget - self._settled - self._held < PER_ATTEMPT:
                return JSONResponse({"error": "Luna attempt or dollar limit reached"}, status_code=429)
            self._completed = None
            try:
                response = await super().forward(encoded, stream=False)
                if self._completed is None:
                    return response
                row = self._completed
                try:
                    result = json.loads(response.body, object_pairs_hook=_unique_review_object)
                except ValueError:
                    result = {}
                usage = usage_tuple(row["model"], row["usage"])
                choices = result.get("choices")
                if (result.get("service_tier") != "default" or usage is None or usage[0] != MODEL
                        or usage[1] > CONTEXT or usage[2] > OUTPUT
                        or not isinstance(choices, list) or len(choices) != 1
                        or not self.validate_provider_message(request, choices[0])):
                    self.stopped = True
                    self.usd = self._settled / 1_000_000_000
                    super().record({"phase": "result", "attempt": row["attempt"], "model": MODEL,
                                    "outcome": "unknown", "reason": "receipt_outside_priced_envelope",
                                    **self.budget_snapshot()})
                    return JSONResponse({"error": "cannot settle provider receipt"}, status_code=502)
                _, prompt, completion, _ = usage
                # Release only the unused part of the upper bound. Never
                # assume a cache hit, short-context rate or unbilled write.
                charge = prompt * INPUT_RATE + completion * OUTPUT_RATE
                # Commit before publishing the lower hold to waiting calls.
                settled = self._settled + charge
                super().record({**row, **self.budget_snapshot(), "settled_nusd": settled, "held_nusd": 0,
                                "charge_nusd": charge, "service_tier_received": "default"})
                self._settled = settled
                self._held = 0
                return response
            except BaseException:
                # Covers cancellation, malformed terminal receipts and failed
                # durable writes. An outstanding journal reservation stands.
                self.stopped = True
                raise
            finally:
                self._completed = None

# Exact AG2 1.3.4 parameter schemas for the two pinned AppReview functions.
# Descriptions are presentation only, but must be plain text and wire-bounded.
APP_REVIEW_PARAMETERS = json.loads('{"present_review_summary":{"additionalProperties":false,"properties":{},"type":"object"},"submit_revision_request":{"additionalProperties":false,"properties":{"action":{"default":"revise","title":"Action","type":"string"},"revision_request":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Revision Request"}},"type":"object"}}')
_TOOL_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).digest()


def _review_call(call):
    if not isinstance(call, dict) or set(call) != {"id", "type", "function"}:
        return False
    if not isinstance(call["id"], str) or not _TOOL_ID.fullmatch(call["id"]) or call["type"] != "function":
        return False
    function = call["function"]
    if not isinstance(function, dict) or set(function) != {"name", "arguments"}:
        return False
    raw = function["arguments"]
    if not isinstance(raw, str):
        return False
    try:
        args = json.loads(raw, object_pairs_hook=_unique_review_object)
    except ValueError:
        return False
    if not isinstance(args, dict):
        return False
    name = function["name"]
    if name == "present_review_summary":
        return not args
    return (
        name == "submit_revision_request"
        and not set(args) - {"action", "revision_request"}
        and args.get("action", "revise") in ("revise", "promote")
        and (args.get("revision_request") is None or isinstance(args["revision_request"], str))
    )


def _unique_review_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate function argument")
    return data


def _review_declarations(tools):
    if not isinstance(tools, list) or len(tools) != len(APP_REVIEW_PARAMETERS):
        return False
    seen = set()
    for declaration in tools:
        if (not isinstance(declaration, dict) or set(declaration) != {"type", "function"}
                or declaration["type"] != "function"):
            return False
        function = declaration["function"]
        if (not isinstance(function, dict) or set(function) != {"name", "description", "parameters"}
                or not isinstance(function["description"], str)):
            return False
        name = function["name"]
        if (not isinstance(name, str) or name not in APP_REVIEW_PARAMETERS or name in seen
                or _digest(function["parameters"]) != _digest(APP_REVIEW_PARAMETERS[name])):
            return False
        seen.add(name)
    return True


class LunaAppReviewBudgetGateway(LunaBudgetGateway):
    """Allow one correlated AppReview exchange on the shared Luna ledger."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._review_state = "initial"
        self._review_prefix = None
        self._review_calls = None

    def validate_request(self, request):
        if "tools" not in request:
            return self._review_state != "awaiting_result" and super().validate_request(request)
        messages = request.get("messages")
        if ("response_format" in request or not _review_declarations(request.get("tools"))
                or not isinstance(messages, list)):
            return False
        continuation = self._review_state == "awaiting_result"
        prefix = messages[:-2] if continuation else messages
        base = {key: value for key, value in request.items() if key not in {"tools", "messages"}}
        if not _standard_chat({**base, "messages": prefix}):
            return False
        if not continuation:
            return self._review_state == "initial"
        caller, result = messages[-2:]
        if (not isinstance(caller, dict) or set(caller) - {"role", "content", "tool_calls"}
                or caller.get("role") != "assistant"
                or (caller.get("content") is not None and not isinstance(caller["content"], str))
                or not isinstance(result, dict) or set(result) != {"role", "tool_call_id", "content"}
                or result["role"] != "tool" or not isinstance(result["content"], str)):
            return False
        calls = caller.get("tool_calls")
        return (isinstance(calls, list) and len(calls) == 1 and _review_call(calls[0])
                and _digest({"messages": prefix, "tools": request["tools"]}) == self._review_prefix
                and _digest(calls) == self._review_calls and result["tool_call_id"] == calls[0]["id"])

    def validate_provider_message(self, request, choice):
        if "tools" not in request:
            return super().validate_provider_message(request, choice)
        if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
            return False
        message = choice["message"]
        if message.get("role") != "assistant":
            return False
        calls = message.get("tool_calls")
        reason = choice.get("finish_reason")
        if self._review_state == "initial" and reason == "tool_calls":
            if not isinstance(calls, list) or len(calls) != 1 or not _review_call(calls[0]):
                return False
            self._review_prefix = _digest({"messages": request["messages"], "tools": request["tools"]})
            self._review_calls = _digest(calls)
            self._review_state = "awaiting_result"
            return True
        if reason != "stop" or calls or not isinstance(message.get("content"), str):
            return False
        self._review_state = "completed"
        return True
