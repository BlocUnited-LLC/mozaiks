"""Isolated, bounded OpenAI text gateway for synthetic journey evidence.

This is an operator test harness, not runtime metering or an account spending cap.
The caller must isolate every journey process and route all provider traffic
through this gateway to obtain a complete journal. Each instance admits one
reviewed model and endpoint. Streaming responses are buffered until their
terminal usage has been checked.
Serving requires a reviewed upper bound in the exact model's pricing profile.
Each physical send reserves that amount before forwarding. Unknown usage keeps
the reservation and stops the gateway.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sys
import time
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

# Preserve the documented direct-script invocation as well as module imports.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import journey_responses

UPSTREAM_ORIGIN = "https://api.openai.com"
ROUTES = {"chat": "/v1/chat/completions", "responses": journey_responses.PATH}
LUNA_PRICING = Path(__file__).with_name("journey_luna_pricing.json")
MAX_REQUEST_BYTES = 2_000_000
MAX_RESPONSE_BYTES = 2_000_000
# A nonstreaming generation may take over 200 s before its first byte.
# Keep a finite bound below the 600 s model and task deadlines.
PROVIDER_TIMEOUT_SECONDS = 240.0


# These fields affect text generation or its presentation. New chargeable
# modalities, tool types and service tiers need their own reviewed profile.
TEXT_CHAT_FIELDS = frozenset({
    "model", "messages", "max_completion_tokens", "max_tokens", "n", "tools", "tool_choice",
    "parallel_tool_calls", "response_format", "modalities", "service_tier", "stream", "stream_options",
    "temperature", "top_p", "stop", "seed", "frequency_penalty", "presence_penalty", "reasoning_effort",
    "store", "user", "metadata", "logit_bias", "logprobs", "top_logprobs",
})


@dataclass(frozen=True)
class StandardTextCeiling:
    max_input_tokens: int
    input_nusd_per_token: int
    output_nusd_per_token: int

    def __post_init__(self) -> None:
        for value in (self.max_input_tokens, self.input_nusd_per_token, self.output_nusd_per_token):
            if type(value) is not int or value <= 0:
                raise ValueError("the standard-text ceiling requires positive integer bounds")

    @classmethod
    def from_pricing(cls, rates: dict[str, Any]) -> StandardTextCeiling:
        ceiling = rates.get("standard_text_ceiling")
        if not isinstance(ceiling, dict):
            raise ValueError("serving requires a reviewed standard_text_ceiling in the model pricing file")
        try:
            return cls(rates["max_input_tokens"], ceiling["input_nusd_per_token"], ceiling["output_nusd_per_token"])
        except KeyError as exc:
            raise ValueError(f"standard-text pricing is missing {exc.args[0]}") from exc

    def charge(self, prompt: int, completion: int) -> int:
        return prompt * self.input_nusd_per_token + completion * self.output_nusd_per_token


@dataclass(frozen=True)
class Limits:
    model: str
    attempts: int
    output_tokens: int
    budget_usd: float | Decimal
    input_per_million: float | Decimal
    cached_per_million: float | Decimal
    output_per_million: float | Decimal
    ceiling: StandardTextCeiling | None = None
    mode: str = "chat"

    def __post_init__(self) -> None:
        if self.mode not in ROUTES or (self.mode == "responses" and self.model != journey_responses.MODEL):
            raise ValueError("unsupported journey model or endpoint")
        if not self.model or type(self.attempts) is not int or self.attempts < 1:
            raise ValueError("model and a positive attempt limit are required")
        if type(self.output_tokens) is not int or self.output_tokens < 1:
            raise ValueError("output limit must be positive")
        if self.mode == "responses" and self.output_tokens < journey_responses.MIN_OUTPUT_TOKENS:
            raise ValueError("Responses requires at least 16 max output tokens")
        for value in (self.budget_usd, self.input_per_million, self.cached_per_million, self.output_per_million):
            if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)) or not math.isfinite(value) or value < 0:
                raise ValueError("budget and rates must be finite non-negative numbers")
        if self.ceiling is not None:
            input_floor = Fraction(str(max(self.input_per_million, self.cached_per_million))) * 1000
            output_floor = Fraction(str(self.output_per_million)) * 1000
            if self.ceiling.input_nusd_per_token < input_floor or self.ceiling.output_nusd_per_token < output_floor:
                raise ValueError("reservation rates cannot be below the model's catalog rates")

    def estimated_total(self, subtotal: float, prompt: int, completion: int, cached: int) -> float:
        if self.mode == "responses":
            if self.ceiling is None:
                raise ValueError("Responses estimates require the reviewed price ceiling")
            return subtotal + self.ceiling.charge(prompt, completion) / 1_000_000_000
        total = (subtotal + (prompt - cached) * (float(self.input_per_million) / 1_000_000)
                 + cached * (float(self.cached_per_million) / 1_000_000)
                 + completion * (float(self.output_per_million) / 1_000_000))
        if not math.isfinite(total):
            raise ValueError("estimated cost exceeds the supported range")
        return total


def usage_tuple(model: Any, usage: Any) -> tuple[str, int, int, int] | None:
    """Return validated provider usage; never infer absent usage as zero."""
    if not isinstance(model, str) or not model or not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    total = usage.get("total_tokens")
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    # The Mongo ledger can represent at most a signed 64-bit integer.
    if type(prompt) is not int or type(completion) is not int or type(total) is not int or type(cached) is not int:
        return None
    if any(not 0 <= x < 2**63 for x in (prompt, completion, total, cached)):
        return None
    if total != prompt + completion or cached > prompt:
        return None
    return model, prompt, completion, cached


def partial_usage(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {}
    result = {
        key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if type(usage.get(key)) is int and usage[key] >= 0
    }
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and type(details.get("cached_tokens")) is int and details["cached_tokens"] >= 0:
        result["cached_prompt_tokens"] = details["cached_tokens"]
    return result


def streaming_usage(body: bytes, model: str) -> tuple[tuple[str, int, int, int] | None, dict[str, int]]:
    """Read terminal OpenAI SSE usage without storing model output."""
    usage = None
    standard_tier = False
    done = False
    partial: dict[str, int] = {}
    for line in body.decode("utf-8").splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if done:
            return None, partial
        if data == "[DONE]":
            done = True
            continue
        if usage is not None:
            return None, partial
        try:
            chunk = json.loads(data)
        except ValueError:
            return None, partial
        if (not isinstance(chunk, dict) or (chunk.get("model") is not None and chunk["model"] != model)
                or chunk.get("service_tier") not in (None, "default")):
            return None, partial
        standard_tier = standard_tier or chunk.get("service_tier") == "default"
        if chunk.get("usage") is not None:
            partial = partial_usage(chunk["usage"])
            usage = usage_tuple(chunk.get("model"), chunk["usage"])
            if usage is None or usage[0] != model or chunk.get("choices") != []:
                return None, partial
    return (usage if done and standard_tier else None), partial


def reconcile_attempts(
    records: list[dict[str, Any]], receipts: list[dict[str, Any]], *,
    app_id: str, user_id: str, chat_ids: set[str], allow_isolated_chatless_auxiliary: bool = False,
) -> dict[str, Any]:
    """Compare provider and scoped ledger usage; identical tuples are ambiguous.

    This is a multiset check, not a provider-response identity proof. Every
    receipt must match the isolated app, user and known journey chats.
    """
    if (not isinstance(app_id, str) or not app_id.strip() or not isinstance(user_id, str) or not user_id.strip()
            or (not chat_ids and not allow_isolated_chatless_auxiliary)
            or any(not isinstance(chat, str) or not chat.strip() for chat in chat_ids)):
        raise ValueError("isolated app, user and a chat or explicit chatless auxiliary scope are required")
    provider: list[tuple[str, int, int, int]] = []
    unknown = 0
    for row in records:
        if row.get("phase") != "result":
            continue
        value = usage_tuple(row.get("model"), row.get("usage"))
        if row.get("outcome") != "completed" or value is None:
            unknown += 1
        else:
            provider.append(value)
    ledger: list[tuple[str, int, int, int]] = []
    invalid = 0
    receipt_ids: set[str] = set()
    for row in receipts:
        event_id = row.get("event_id")
        chat = row.get("chat_id")
        eligible_chat = chat in chat_ids or (
            allow_isolated_chatless_auxiliary and chat is None and row.get("execution_kind") == "auxiliary"
        )
        if (not isinstance(event_id, str) or not event_id
                or event_id in receipt_ids or row.get("app_id") != app_id or row.get("user_id") != user_id
                or not eligible_chat):
            invalid += 1
            continue
        receipt_ids.add(event_id)
        value = usage_tuple(row.get("model_name"), {
            "prompt_tokens": row.get("prompt_tokens"),
            "completion_tokens": row.get("completion_tokens"),
            "total_tokens": row.get("total_tokens"),
            "prompt_tokens_details": {"cached_tokens": row.get("cached_prompt_tokens")},
        })
        if value is None:
            invalid += 1
        else:
            ledger.append(value)
    p, r = Counter(provider), Counter(ledger)
    ambiguous = sum(count for value, count in p.items() if count > 1 and r[value] > 0)
    missing = sum((p - r).values())
    extra = sum((r - p).values())
    attempt_ids = [row.get("attempt") for row in records if row.get("phase") == "attempt"]
    result_ids = [row.get("attempt") for row in records if row.get("phase") == "result"]
    attempts, results = len(attempt_ids), len(result_ids)
    expected = [(phase, i) for i in attempt_ids for phase in ("attempt", "result")]
    pairs = [(row.get("phase"), row.get("attempt")) for row in records]
    valid_prefix = (attempts > 0 and all(type(i) is int and i > 0 for i in attempt_ids + result_ids)
                    and attempt_ids == list(range(1, attempts + 1)) and result_ids == attempt_ids[:results]
                    and attempts - results in (0, 1) and pairs == expected[:len(pairs)])
    valid_journal = valid_prefix and attempts == results
    return {
        "attempts": attempts, "results": results, "unknown": unknown + max(0, attempts - results),
        "missing_receipts": missing, "extra_receipts": extra, "invalid_receipts": invalid,
        "ambiguous_calls": ambiguous, "valid_journal": valid_journal, "valid_prefix": valid_prefix,
        "reconciled": valid_journal and not (unknown or invalid or missing or extra or ambiguous),
        "method": "model_and_usage_multiset_not_provider_identity",
    }


def _chat_accepts(payload: dict, output_limit: int) -> bool:
    if payload.keys() - TEXT_CHAT_FIELDS:
        return False
    output = payload.get("max_completion_tokens", payload.get("max_tokens"))
    tools = payload.get("tools", [])
    messages = payload.get("messages")
    def text_only(message: Any) -> bool:
        if not isinstance(message, dict) or message.keys() - {
            "role", "name", "content", "tool_calls", "tool_call_id", "function_call", "refusal",
        }:
            return False
        content = message.get("content")
        return (content is None or isinstance(content, str) or (
            isinstance(content, list) and all(
                isinstance(part, dict) and part.keys() == {"type", "text"}
                and part["type"] == "text" and isinstance(part["text"], str)
                for part in content
            )
        ))
    stream = payload.get("stream", False)
    stream_options = payload.get("stream_options")
    if (type(stream) is not bool or type(payload.get("n", 1)) is not int or payload.get("n", 1) != 1
            or type(output) is not int or not 0 < output <= output_limit
            or ("max_completion_tokens" in payload and "max_tokens" in payload)
            or not isinstance(tools, list) or any(
                not isinstance(tool, dict) or tool.keys() != {"type", "function"} or tool["type"] != "function"
                or not isinstance(tool["function"], dict)
                or tool["function"].keys() - {"name", "description", "parameters", "strict"} for tool in tools
            )
            or not isinstance(messages, list) or not messages or not all(text_only(m) for m in messages)
            or payload.get("store", False) is not False or payload.get("service_tier", "default") != "default"
            or payload.get("modalities", ["text"]) != ["text"]
            or (stream_options is not None and stream_options != {"include_usage": True})):
        return False
    return True


def _allowance_path(journal: Path) -> Path:
    return journal.with_name(journal.name + ".allowance.json")


def _claim_path(journal: Path) -> Path:
    return journal.with_name(journal.name + ".claimed")


def _allowance(journal: Path, limits: Limits, price_hash: str | None) -> dict:
    return {"journal": str(journal.resolve()), "model": limits.model, "endpoint": ROUTES[limits.mode],
            "pricing_sha256": price_hash, "max_attempts": limits.attempts,
            "max_output_tokens": limits.output_tokens,
            "budget_nusd": int(Fraction(str(limits.budget_usd)) * 1_000_000_000)}


def authorize_responses(journal: Path, limits: Limits, price_hash: str) -> str:
    """Bind the operator allowance to one journal before a gateway can serve."""
    if limits.mode != "responses" or journal.exists() or _claim_path(journal).exists():
        raise ValueError("Responses authorization requires an unused journal path")
    grant_id = secrets.token_hex(32)
    fd = os.open(_allowance_path(journal), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({**_allowance(journal, limits, price_hash), "grant_id": grant_id}, handle)
        handle.flush()
        os.fsync(handle.fileno())

    return grant_id


def _failure_kind(exc: BaseException) -> str:
    # Never put an upstream body, URL, or exception message in the journal.
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, TimeoutError):
        return "deadline"
    if isinstance(exc, httpx.TimeoutException):
        return "transport_timeout"
    if isinstance(exc, httpx.TransportError):
        return "transport_error"
    return "unverified_response"


class ProviderGateway:
    def __init__(self, *, limits: Limits, token: str, upstream_key: str, client: httpx.AsyncClient, journal: Path,
                 pricing_sha256: str | None = None, lease_expiry_utc: int | None = None):
        # A supervising launcher supplies its verified stop time, net of cleanup.
        # Recheck both clocks after queueing so clock rollback cannot renew a lease.
        self.lease_expiry_utc = lease_expiry_utc
        self.lease_deadline: float | None = None
        if lease_expiry_utc is not None:
            now = time.time()
            if type(lease_expiry_utc) is not int or not now + PROVIDER_TIMEOUT_SECONDS < lease_expiry_utc < 2**63:
                raise ValueError("provider lease must cover a full request before consuming the grant")
            self.lease_deadline = time.monotonic() + (lease_expiry_utc - now)
        if not token or not upstream_key or hmac.compare_digest(token, upstream_key):
            raise ValueError("distinct nonempty local token and upstream credential are required")
        if limits.ceiling is None:
            raise ValueError("serving requires a reviewed standard_text_ceiling in the model pricing file")
        self.instance: str | None = None
        if limits.mode == "responses":
            if not pricing_sha256 or not _allowance_path(journal).exists():
                raise ValueError("Responses requires an existing allowance for this journal")
            approved = json.loads(_allowance_path(journal).read_bytes())
            grant_id = approved.pop("grant_id", None) if isinstance(approved, dict) else None
            if not isinstance(grant_id, str) or not re.fullmatch(r"[a-f0-9]{64}", grant_id):
                raise ValueError("Responses allowance lacks its original grant ID")
            self.instance = grant_id
            if approved != _allowance(journal, limits, pricing_sha256):
                raise ValueError("journal, pricing or limits differ from the Responses allowance")
            # A consumed grant stays consumed even if the evidence journal moves.
            fd = os.open(_claim_path(journal), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(b"claimed\n")
                handle.flush()
                os.fsync(handle.fileno())
        self.ceiling = limits.ceiling
        self.budget_nusd = int(Fraction(str(limits.budget_usd)) * 1_000_000_000)
        self.reserve_nusd = self.ceiling.charge(self.ceiling.max_input_tokens, limits.output_tokens)
        self.committed_nusd = 0
        self.limits, self.token, self.key, self.client, self.journal = limits, token, upstream_key, client, journal
        self.attempts = 0
        self.usd = 0.0
        self.stopped = False
        self.lock = asyncio.Lock()
        self.pending = 0
        self.pricing_sha256 = pricing_sha256
        fd = os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)

    def record(self, value: dict[str, Any]) -> None:
        try:
            with self.journal.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(value, separators=(",", ":")) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            self.stopped = True
            raise

    def authorized(self, request: Request) -> bool:
        return hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {self.token}".encode())

    async def dispatch(self, request: Request) -> Response:
        if not self.authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        expected = request.headers.get("x-mozaiks-journey-instance")
        if self.limits.mode == "responses" and expected != self.instance:
            return JSONResponse({"error": "journey gateway instance changed"}, status_code=409)
        try:
            body_buffer = bytearray()
            async for chunk in request.stream():
                body_buffer.extend(chunk)
                if len(body_buffer) > MAX_REQUEST_BYTES:
                    return JSONResponse({"error": "request too large"}, status_code=413)
            body = bytes(body_buffer)
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            payload = None
        if not isinstance(payload, dict) or payload.get("model") != self.limits.model:
            return JSONResponse({"error": "unsupported request"}, status_code=400)
        responses = self.limits.mode == "responses"
        accepts = journey_responses.accepts if responses else _chat_accepts
        if not accepts(payload, self.limits.output_tokens):
            return JSONResponse({"error": "unsupported request limits or tools"}, status_code=400)
        stream = payload.get("stream", False)
        payload["service_tier"] = "default"
        payload["store"] = False
        if stream and not responses:
            payload["stream_options"] = {"include_usage": True}
        output_limit = payload["max_output_tokens"] if responses else self.limits.output_tokens
        # Forward precisely the parsed and checked values, including when the
        # original JSON contained duplicate keys.
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if self.pending >= self.limits.attempts:
            return JSONResponse({"error": "provider queue full"}, status_code=429)
        self.pending += 1
        try:
            return await self.forward(body, stream=stream, output_limit=output_limit, request=request)
        finally:
            self.pending -= 1

    async def forward(self, body: bytes, *, stream: bool, output_limit: int, request: Request) -> Response:
        async with self.lock:
            # A worker may have disconnected while another send held the lock.
            # Past this point an interrupted upstream request retains its reservation.
            if await request.is_disconnected():
                return JSONResponse({"error": "worker disconnected before admission"}, status_code=499)
            if (self.stopped or self.attempts >= self.limits.attempts
                    or self.committed_nusd + self.reserve_nusd > self.budget_nusd):
                return JSONResponse({"error": "provider gate stopped"}, status_code=429)
            started = time.monotonic()
            if self.lease_expiry_utc is not None and self.lease_deadline is not None:
                remaining = min(self.lease_expiry_utc - time.time(), self.lease_deadline - started)
                if remaining <= PROVIDER_TIMEOUT_SECONDS:
                    self.stopped = True
                    return JSONResponse({"error": "insufficient provider lease"}, status_code=429)
            # Correlate a send even when no provider response headers arrive.
            client_request_id = secrets.token_hex(16)
            self.committed_nusd += self.reserve_nusd
            self.attempts += 1
            number = self.attempts
            self.record({"phase": "attempt", "attempt": number, "model": self.limits.model,
                         "client_request_id": client_request_id,
                         "endpoint": ROUTES[self.limits.mode], "pricing_sha256": self.pricing_sha256, "max_attempts": self.limits.attempts,
                         "max_output_tokens": self.limits.output_tokens, "budget_usd": float(self.limits.budget_usd),
                         "budget_nusd": self.budget_nusd, "reserved_max_nusd": self.reserve_nusd,
                         "committed_nusd": self.committed_nusd})
            response_status = None
            partial: dict[str, int] = {}
            try:
                seconds = PROVIDER_TIMEOUT_SECONDS - (time.monotonic() - started)
                if self.lease_expiry_utc is not None:
                    seconds = min(seconds, self.lease_expiry_utc - time.time())
                if seconds <= 0:
                    raise TimeoutError
                async with asyncio.timeout(seconds), self.client.stream(
                    "POST", UPSTREAM_ORIGIN + ROUTES[self.limits.mode], content=body,
                    timeout=httpx.Timeout(seconds, connect=min(10.0, seconds)),
                    headers={"authorization": f"Bearer {self.key}", "content-type": "application/json",
                             "X-Client-Request-Id": client_request_id},
                ) as response:
                    response_status = response.status_code
                    chunks = bytearray()
                    async for chunk in response.aiter_bytes():
                        chunks.extend(chunk)
                        if len(chunks) > MAX_RESPONSE_BYTES:
                            raise ValueError("response too large")
                    normalized = None
                    if self.limits.mode == "responses":
                        normalized, partial = journey_responses.receipt(bytes(chunks), stream=stream)
                        usage = usage_tuple(self.limits.model, normalized)
                    elif stream:
                        usage, partial = streaming_usage(bytes(chunks), self.limits.model)
                    else:
                        data = json.loads(chunks)
                        partial = partial_usage(data.get("usage")) if isinstance(data, dict) else {}
                        usage = usage_tuple(data.get("model"), data.get("usage")) if isinstance(data, dict) else None
                        if isinstance(data, dict) and data.get("service_tier") != "default":
                            raise ValueError("provider response uses an unpriced service tier")
                    if response.status_code != 200 or usage is None or usage[0] != self.limits.model:
                        raise ValueError("provider response cannot be reconciled")
                    _, prompt, completion, cached = usage
                    if prompt > self.ceiling.max_input_tokens or completion > output_limit:
                        raise ValueError("provider receipt exceeds its reserved token bounds")
                    self.usd = self.limits.estimated_total(self.usd, prompt, completion, cached)
            except (Exception, asyncio.CancelledError) as exc:
                self.stopped = True
                self.record({"phase": "result", "attempt": number, "model": self.limits.model, "outcome": "unknown",
                             "failure_kind": _failure_kind(exc), "elapsed_ms": int((time.monotonic() - started) * 1000),
                             "status": response_status, "partial_usage": partial, "committed_nusd": self.committed_nusd})
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return JSONResponse({"error": "provider call failed or usage unavailable"}, status_code=502)
            safe_usage = normalized or {"prompt_tokens": prompt, "completion_tokens": completion,
                                        "total_tokens": prompt + completion, "prompt_tokens_details": {"cached_tokens": cached}}
            # Release unused capacity only after the completed receipt is durable.
            charge_nusd = self.ceiling.charge(prompt, completion)
            settled_nusd = self.committed_nusd - self.reserve_nusd + charge_nusd
            self.record({"phase": "result", "attempt": number, "model": self.limits.model,
                         "outcome": "completed", "status": 200, "usage": safe_usage, "estimated_usd": self.usd,
                         "charge_ceiling_nusd": charge_nusd, "committed_nusd": settled_nusd})
            self.committed_nusd = settled_nusd
            # A queued worker may have timed out while the provider was busy.
            # Keep the verified receipt, but do not admit its automatic retry.
            self.stopped = True
            if await request.is_disconnected():
                return JSONResponse({"error": "worker disconnected during provider call"}, status_code=499)
            self.stopped = False
            return Response(content=bytes(chunks), status_code=200,
                            media_type="text/event-stream" if stream else "application/json")


def make_app(gateway: ProviderGateway) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_api_route(ROUTES[gateway.limits.mode], gateway.dispatch, methods=["POST"])
    if gateway.limits.mode == "responses":
        @app.get("/_mozaiks/journey")
        async def qualification(request: Request):
            if not gateway.authorized(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            if request.headers.get("x-mozaiks-journey-instance") != gateway.instance:
                return JSONResponse({"error": "original journey grant required"}, status_code=409)
            return {"instance": gateway.instance, "model": gateway.limits.model,
                    "max_output_tokens": gateway.limits.output_tokens}

    return app


def pricing_rates(path: Path, model: str) -> tuple[dict[str, Any], str]:
    raw = path.read_bytes()
    catalog = json.loads(raw, parse_float=Decimal)
    rates = catalog.get("models", catalog)[model]
    if not isinstance(rates, dict) or rates.get("provider") != "openai" or rates.get("mode") not in ROUTES:
        raise ValueError("the exact model must have a supported OpenAI pricing entry")
    if rates["mode"] == "responses":
        reviewed = json.loads(LUNA_PRICING.read_bytes(), parse_float=Decimal)["models"]
        if model != journey_responses.MODEL or rates != reviewed[model]:
            raise ValueError("Luna requires the reviewed standard-text Responses pricing profile")
    Limits(model, 1, 1, 1.0, rates["input_per_1m_usd"], rates["cached_input_per_1m_usd"],
           rates["output_per_1m_usd"])
    return rates, hashlib.sha256(raw).hexdigest()


def summarize_reconciliation(
    records: list[dict[str, Any]], receipts: list[dict[str, Any]], *, limits: Limits, pricing_sha256: str,
    app_id: str, user_id: str, chat_ids: set[str], allow_isolated_chatless_auxiliary: bool = False,
) -> dict[str, Any]:
    comparison = reconcile_attempts(records, receipts, app_id=app_id, user_id=user_id, chat_ids=chat_ids,
                                    allow_isolated_chatless_auxiliary=allow_isolated_chatless_auxiliary)
    attempts = [row for row in records if row.get("phase") == "attempt"]
    valid_config = bool(attempts) and all(
        row.get("model") == limits.model and row.get("pricing_sha256") == pricing_sha256
        and row.get("endpoint", "/v1/chat/completions") == ROUTES[limits.mode] for row in attempts
    )
    totals = {"prompt_tokens": 0, "completion_tokens": 0, "cached_prompt_tokens": 0}
    subtotal = 0.0
    for row in records:
        if row.get("phase") != "result" or row.get("outcome") != "completed":
            continue
        value = usage_tuple(row.get("model"), row.get("usage"))
        if value is None or value[0] != limits.model:
            valid_config = False
            continue
        _, prompt, completion, cached = value
        totals["prompt_tokens"] += prompt
        totals["completion_tokens"] += completion
        totals["cached_prompt_tokens"] += cached
        try:
            subtotal = limits.estimated_total(subtotal, prompt, completion, cached)
        except ValueError:
            valid_config = False
    stages: dict[str, dict[str, int]] = {}
    seen: set[str] = set()
    for row in receipts:
        event_id = row.get("event_id")
        chat = row.get("chat_id")
        eligible = chat in chat_ids or (allow_isolated_chatless_auxiliary and chat is None
                                       and row.get("execution_kind") == "auxiliary")
        if (not isinstance(event_id, str) or not event_id or event_id in seen or row.get("app_id") != app_id
                or row.get("user_id") != user_id or not eligible):
            continue
        seen.add(event_id)
        stage = str(row.get("workflow_name") or ("auxiliary" if row.get("execution_kind") == "auxiliary" else "unknown"))
        stage_totals = stages.setdefault(stage, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                                                 "cached_prompt_tokens": 0})
        if all(type(row.get(key)) is int and row[key] >= 0
               for key in ("prompt_tokens", "completion_tokens", "cached_prompt_tokens")):
            stage_totals["calls"] += 1
            for key in ("prompt_tokens", "completion_tokens", "cached_prompt_tokens"):
                stage_totals[key] += row[key]
    complete = bool(comparison["reconciled"] and valid_config)
    known = bool(comparison["valid_prefix"] and valid_config)
    return {
        "model": limits.model, "pricing_sha256": pricing_sha256, "comparison": comparison,
        "pricing_and_model_match": valid_config, "known_provider_tokens": totals if known else None,
        "estimate_basis": "standard_text_charge_ceiling" if limits.mode == "responses" else "catalog_estimate",
        "known_estimated_usd": subtotal if known else None, "complete_estimated_usd": subtotal if complete else None,
        "receipt_stage_observations": stages,
        "qualification": "gateway observations require separately verified exclusive provider routing",
    }


def _usd_argument(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("expected a dollar amount") from exc
    if not amount.is_finite() or amount < 0:
        raise argparse.ArgumentTypeError("expected a finite non-negative dollar amount")
    return amount


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", required=True, type=int)
    authorize = commands.add_parser("authorize-responses", help="Bind one offline allowance to an unused journal")
    for command in (serve, authorize):
        command.add_argument("--max-attempts", required=True, type=int)
        command.add_argument("--max-output-tokens", required=True, type=int)
        command.add_argument("--max-usd", required=True, type=_usd_argument)
    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("--ledger", required=True, type=Path)
    reconcile.add_argument("--app-id", required=True)
    reconcile.add_argument("--user-id", required=True)
    reconcile.add_argument("--chat-id", action="append", default=[])
    reconcile.add_argument("--allow-isolated-chatless-auxiliary", action="store_true")
    for command in (serve, authorize, reconcile):
        command.add_argument("--model", required=True)
        command.add_argument("--pricing-file", required=True, type=Path)
        command.add_argument("--journal", required=True, type=Path)
    args = parser.parse_args()
    rates, pricing_sha256 = pricing_rates(args.pricing_file, args.model)
    if args.command == "reconcile":
        records = [json.loads(line) for line in args.journal.read_text(encoding="utf-8").splitlines()]
        ledger = json.loads(args.ledger.read_text(encoding="utf-8"))
        receipts = ledger.get("events") if isinstance(ledger, dict) else ledger
        if not isinstance(receipts, list) or any(not isinstance(row, dict) for row in records + receipts):
            parser.error("journal and ledger must contain JSON objects")
        ceiling = StandardTextCeiling.from_pricing(rates) if rates["mode"] == "responses" else None
        limits = Limits(args.model, 1, journey_responses.MIN_OUTPUT_TOKENS if ceiling else 1, 1.0,
                        rates["input_per_1m_usd"], rates["cached_input_per_1m_usd"],
                        rates["output_per_1m_usd"], ceiling, rates["mode"])
        report = summarize_reconciliation(records, receipts, limits=limits, pricing_sha256=pricing_sha256,
                                          app_id=args.app_id, user_id=args.user_id, chat_ids=set(args.chat_id),
                                          allow_isolated_chatless_auxiliary=args.allow_isolated_chatless_auxiliary)
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        raise SystemExit(0 if report["complete_estimated_usd"] is not None else 1)
    if args.model == journey_responses.MODEL and rates["mode"] != "responses":
        parser.error("Luna acceptance requires the Responses profile")
    if rates["mode"] == "responses" and args.max_output_tokens > rates["max_output_tokens"]:
        parser.error("output allowance exceeds the Luna model maximum")
    ceiling = StandardTextCeiling.from_pricing(rates)
    limits = Limits(args.model, args.max_attempts, args.max_output_tokens, args.max_usd,
                    rates["input_per_1m_usd"], rates["cached_input_per_1m_usd"], rates["output_per_1m_usd"], ceiling, rates["mode"])
    if args.command == "authorize-responses":
        print(authorize_responses(args.journal, limits, pricing_sha256))
        return
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    client = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(retries=0), trust_env=False)
    gateway = ProviderGateway(limits=limits, token=os.environ.get("JOURNEY_GATEWAY_TOKEN", ""),
                              upstream_key=os.environ.get("JOURNEY_UPSTREAM_OPENAI_API_KEY", ""),
                              client=client, journal=args.journal, pricing_sha256=pricing_sha256)
    import uvicorn
    uvicorn.run(make_app(gateway), host="127.0.0.1", port=args.port, access_log=False, log_config=None)


if __name__ == "__main__":
    main()
