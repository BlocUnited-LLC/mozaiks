"""One loopback Studio ValueEngine turn over the production HTTP/WebSocket routes."""
import asyncio
import json
from urllib.parse import urlsplit

import httpx
import websockets

BASE = "http://127.0.0.1:8000"
GATEWAY = "http://fixture-gateway:8765"
BRIEF = "Build a private reading list for readers to save books and make a short reading plan."
ACK = "I have enough detail to plan the reading list."


class Stop(RuntimeError):
    def __init__(self, stage, status=None, reason=None, counts=None):
        self.stage, self.status, self.reason = stage, status, reason
        self.counts = counts


def transition_reason(response):
    try:
        body = response.json()
    except ValueError:
        return "other"
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, list) and response.status_code == 422:
        return "validation"
    message = detail.lower() if isinstance(detail, str) else ""
    if any(marker in message for marker in (
        "token balance", "balance exhausted", "upgrade your ai plan", "insufficient tokens",
    )):
        return "wallet_balance"
    if any(marker in message for marker in (
        "selected model", "allowed model provider", "workflow run model", "workspace model settings",
    )):
        return "model"
    if any(marker in message for marker in (
        "registered build target", "selected build target", "transition source session",
        "persisted build target", "registered build session",
    )):
        return "target_state"
    return "other"


async def request(client, method, path, stage, **kwargs):
    try:
        response = await client.request(method, path, **kwargs)
        if not response.is_success:
            reason = transition_reason(response) if stage == "greenfield_transition" else None
            raise Stop(stage, response.status_code, reason)
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise Stop(stage) from None


def socket_path(launch):
    path = launch.get("websocket_url")
    if launch.get("workflow_id") != "ValueEngine" or not isinstance(path, str):
        raise Stop("transition_workflow")
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or parts.query or parts.fragment or not parts.path.startswith("/ws/ValueEngine/"):
        raise Stop("transition_socket")
    return "ws://127.0.0.1:8000" + path


EVENTS = ("meta", "ping", "awaiting_reply", "run_complete", "text", "tool", "error", "other", "submitted")

def socket_error(data):
    code = data.get("error_code") or data.get("code")
    message = " ".join(str(data.get(key) or "") for key in ("message", "error", "close_reason")).lower()
    if any(value in message for value in ("token balance", "balance exhausted", "insufficient tokens")):
        return "wallet_balance"
    if code in ("WORKFLOW_PREREQS_NOT_MET", "PREREQ_VALIDATION_ERROR"):
        return "prerequisites"
    if code in ("WORKFLOW_EXECUTION_FAILED", "WORKFLOW_SESSION_TERMINAL"):
        return "workflow_refused"
    if code in ("CHAT_BUSY", "SCHEMA_VALIDATION_FAILED"):
        return "input_refused"
    if "provider key" in message or "selected model" in message:
        return "model"
    return "server_error"


async def receive_turn(launch):
    sent = False
    counts = dict.fromkeys(EVENTS, 0)
    pause_agent = None
    chat = launch.get("chat_id")
    if not isinstance(chat, str) or not chat:
        raise Stop("transition_chat")
    path = socket_path(launch)
    stage = "value_engine_socket"
    try:
        async with asyncio.timeout(28), websockets.connect(path, open_timeout=5, close_timeout=2,
                                                           ping_interval=None, max_size=1048576) as ws:
            stage = "value_engine_prompt"
            async for raw in ws:
                frame = json.loads(raw)
                kind = frame.get("type")
                data = frame.get("data") or {}
                category = {
                    "chat_meta": "meta", "ping": "ping", "chat.awaiting_reply": "awaiting_reply",
                    "chat.run_complete": "run_complete", "chat.tool_call": "tool",
                    "chat.text": "text", "chat.stream_end": "text", "chat.print": "text",
                    "error": "error", "chat.error": "error", "chat.failed": "error",
                }.get(kind, "other")
                counts[category] += 1
                if category == "ping":
                    await ws.send(json.dumps({"type": "client.pong", "chat_id": chat}))
                elif category == "error":
                    raise Stop(stage, reason=socket_error(data), counts=counts)
                elif category == "awaiting_reply":
                    pause_agent = data.get("source_agent")
                elif category == "run_complete":
                    status = str(data.get("status") or "").strip().lower()
                    if status == "failed" or data.get("failed") is True:
                        raise Stop(stage, reason=socket_error(data), counts=counts)
                    if not sent and (status == "paused" or data.get("awaiting_user_input") is True):
                        if (data.get("chat_id") or chat) != chat or (data.get("agent") or pause_agent) not in (
                            None, "", "ValueInterviewAgent",
                        ):
                            raise Stop(stage, reason="prompt_mismatch", counts=counts)
                        await asyncio.sleep(2)
                        await ws.send(json.dumps({"type": "user.input.submit", "chat_id": chat, "text": BRIEF,
                                                  "context": {"source": "live_journey_driver",
                                                              "conversation_mode": "workflow"}}))
                        sent = True
                        counts["submitted"] = 1
                        stage = "value_engine_ack"
                elif not sent and category == "tool" and (
                    data.get("interaction_type") == "input_request" or data.get("component_type") == "UserInputRequest"
                ) and data.get("awaiting_response") is True:
                    await ws.send(json.dumps({"type": "tool_call_response", "tool_call_id": data["tool_call_id"],
                                              "response": {"status": "submitted", "text": BRIEF,
                                                           "user_input": BRIEF, "user_response": BRIEF}}))
                    sent = True
                    counts["submitted"] = 1
                    stage = "value_engine_ack"
                elif sent and category == "text":
                    agent = data.get("agent") or data.get("sender") or data.get("name")
                    content = data.get("content") or data.get("full_content")
                    if agent == "ValueInterviewAgent" and not data.get("_mozaiks_hide") and content == ACK:
                        return
    except TimeoutError:
        raise Stop(stage, reason="no_event" if not sum(counts.values()) else "prompt_mismatch", counts=counts) from None
    except (OSError, ValueError, websockets.exceptions.WebSocketException):
        raise Stop(stage, reason="socket_error", counts=counts) from None
    raise Stop(stage, reason="socket_closed", counts=counts)


async def main():
    async with httpx.AsyncClient(base_url=BASE, timeout=5, trust_env=False, follow_redirects=False) as client:
        before = await request(client, "GET", GATEWAY + "/fixture/ready", "gateway_before")
        if before != {"ready": True, "synthetic_posts": 0, "admitted": 0}:
            raise Stop("gateway_before")
        await request(client, "GET", "/api/transitions/app_type_selector", "selector_contract")
        record = await request(client, "POST", "/api/studio/apps", "app_registration", json={})
        app = record.get("app", {})
        if app.get("owner_user_id") != "anonymous" or app.get("chat_app_id") != "mozaiks-factory":
            raise Stop("app_registration_scope")
        registry = app.get("build_registry_id")
        if not isinstance(registry, str) or not registry:
            raise Stop("app_registration_shape")
        launch = await request(client, "POST", "/api/transitions/resolve", "greenfield_transition", json={
            "transition_id": "app_type_selector", "option_id": "greenfield_app", "journey_id": "build",
            "app_id": app["chat_app_id"], "user_id": "anonymous",
            "context_variables": {"monetization_enabled": False, "builder_options": {}},
            "build_registry_id": registry,
        })
        await receive_turn(launch)
        after = await request(client, "GET", GATEWAY + "/fixture/ready", "gateway_after")
        if after != {"ready": True, "synthetic_posts": 1, "admitted": 1}:
            raise Stop("gateway_after")
        response = await client.post(GATEWAY + "/v1/chat/completions", json={
            "model": "gpt-5-nano", "max_completion_tokens": 4097,
            "messages": [{"role": "user", "content": "Synthetic limit check"}],
        }, headers={"Authorization": "Bearer factory-inert-fixture"})
        if response.status_code != 400:
            raise Stop("oversize", response.status_code)
        if await request(client, "GET", GATEWAY + "/fixture/ready", "gateway_after") != after:
            raise Stop("oversize_forwarded")
        print(json.dumps({"phase": "studio_value_interview", "typed_ack_observed": True,
                          "synthetic_posts": 1, "admitted": 1, "oversize_denied": True}))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Stop as error:
        print(json.dumps({"phase": "studio_value_interview", "failed_stage": error.stage,
                          "http_status": error.status, "reason": error.reason, "event_counts": error.counts}))
        raise SystemExit(1) from None
    except (httpx.HTTPError, OSError, ValueError, AttributeError, KeyError, TypeError):
        print(json.dumps({"phase": "studio_value_interview", "failed_stage": "unexpected_transport"}))
        raise SystemExit(1) from None
