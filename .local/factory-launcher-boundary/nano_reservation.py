"""Campaign-local hard admission bound for one six-call PrivaNote qualification.

Amounts are integer billionths of a US dollar. The exclusive, fsynced meter
journal belongs to one serial campaign. An unmatched attempt retains its
entire reservation, including if the process dies during the provider call.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal
import json
import os

from fastapi.responses import JSONResponse
from scripts.journey_provider_meter import ProviderGateway, usage_tuple


MODEL = "gpt-5-nano"
# The published context window bounds all tokens used by one inference. We
# reserve its full size as uncached input, plus output again conservatively.
CONTEXT = 400_000
# Secondary wire-size guard, never used as a token conversion or for pricing.
MAX_WIRE_BYTES = 128 * 1024
OUTPUT = 4096
INPUT_RATE, CACHED_RATE, OUTPUT_RATE = 50, 5, 400  # nanodollars per token
MAX_ATTEMPTS = 6
PER_ATTEMPT = CONTEXT * INPUT_RATE + OUTPUT * OUTPUT_RATE
SIX_CALL_MAX = MAX_ATTEMPTS * PER_ATTEMPT
RATE_SOURCE = "https://developers.openai.com/api/docs/models/gpt-5-nano"


def _standard_chat(body):
    # The shared meter has already validated and normalized JSON. Permit only
    # this campaign's one non-streaming, text-only Chat Completions operation.
    if set(body) - {"model", "messages", "response_format", "stream", "temperature",
                    "max_completion_tokens", "service_tier"}:
        return False
    if (body.get("model") != MODEL or type(body.get("max_completion_tokens")) is not int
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


class NanoBudgetGateway(ProviderGateway):
    """Preserve ProviderGateway's validation, serial forwarding, and usage journal."""

    def __init__(self, *, limits, client, **kwargs):
        if ((limits.model, limits.output_tokens) != (MODEL, OUTPUT)
                or not 1 <= limits.attempts <= MAX_ATTEMPTS
                or (limits.input_per_million, limits.cached_per_million, limits.output_per_million)
                != (0.05, 0.005, 0.40) or client.follow_redirects):
            raise ValueError("PrivaNote requires the pinned Nano limits, prices and no redirects")
        amount = Decimal(str(limits.budget_usd)) * 1_000_000_000
        if amount != amount.to_integral_value() or not 0 <= amount <= SIX_CALL_MAX:
            raise ValueError("Run budget must be exact nanodollars within the six-attempt ceiling")
        self._budget = int(amount)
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
        return {"budget_nusd": self._budget, "per_attempt_nusd": PER_ATTEMPT,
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

    async def forward(self, body, *, stream):
        request = json.loads(body)
        if stream or not _standard_chat(request):
            return JSONResponse({"error": "unsupported PrivaNote request"}, status_code=400)
        # Omitting this field means "auto" in the API, which can inherit project pricing.
        request["service_tier"] = "default"
        encoded = json.dumps(request, separators=(",", ":")).encode()
        if len(encoded) > MAX_WIRE_BYTES:
            return JSONResponse({"error": "PrivaNote request exceeds its wire-size limit"}, status_code=413)
        async with self._admission:
            if self.stopped or self.attempts >= self.limits.attempts or self._budget - self._settled - self._held < PER_ATTEMPT:
                return JSONResponse({"error": "PrivaNote attempt or dollar limit reached"}, status_code=429)
            self._completed = None
            try:
                response = await super().forward(encoded, stream=False)
                if self._completed is None:
                    return response
                row = self._completed
                result = json.loads(response.body)
                usage = usage_tuple(row["model"], row["usage"])
                choices = result.get("choices")
                if (result.get("service_tier") != "default" or usage is None or usage[0] != MODEL
                        or usage[1] > CONTEXT or usage[2] > OUTPUT
                        or not isinstance(choices, list) or len(choices) != 1):
                    self.stopped = True
                    self.usd = self._settled / 1_000_000_000
                    super().record({"phase": "result", "attempt": row["attempt"], "model": MODEL,
                                    "outcome": "unknown", "reason": "receipt_outside_priced_envelope",
                                    **self.budget_snapshot()})
                    return JSONResponse({"error": "cannot settle provider receipt"}, status_code=502)
                _, prompt, completion, cached = usage
                charge = (prompt - cached) * INPUT_RATE + cached * CACHED_RATE + completion * OUTPUT_RATE
                # Commit before publishing the lower hold to waiting calls.
                settled = self._settled + charge
                super().record({**row, "budget_nusd": self._budget, "settled_nusd": settled, "held_nusd": 0,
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
