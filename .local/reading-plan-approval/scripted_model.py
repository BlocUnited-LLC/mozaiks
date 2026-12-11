"""Bounded synthetic Chat Completions fixture with no upstream client."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

PLAN = "Read one chapter and note one question."
TOKEN = "reading-approval-synthetic"
MODEL = "gpt-6-luna"
MAX_BODY = 65536


def reply(body, index):
    messages = body.get("messages")
    if (body.get("model") != MODEL or body.get("stream") not in (None, False)
            or not isinstance(messages, list) or not 1 <= len(messages) <= 18):
        raise ValueError("unexpected fixture model request")
    tools = [tool.get("function", {}).get("name") for tool in body.get("tools") or []]
    if tools != ["approve_plan"]:
        raise ValueError("unexpected fixture tool set")
    assistant = {"role": "assistant", "content": json.dumps({"reading_plan": PLAN})}
    reason = "stop"
    if messages[-1].get("role") != "tool":
        tool_call = {"id": f"call_fixture_{index}", "type": "function", "function": {
            "name": "approve_plan",
            "arguments": json.dumps({"book_id": "fixture-reader-a-book", "proposal": {"reading_plan": PLAN}}),
        }}
        assistant.update(content=None, tool_calls=[tool_call])
        reason = "tool_calls"
    elif not str(messages[-1].get("tool_call_id", "")).startswith("call_fixture_"):
        raise ValueError("unexpected fixture continuation")
    return {"id": f"reading_fixture_{index}", "object": "chat.completion", "created": 1, "model": MODEL,
            "choices": [{"index": 0, "message": assistant, "finish_reason": reason}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


class Model(BaseHTTPRequestHandler):
    request_limit = 8
    reply = staticmethod(reply)

    def setup(self):
        self.request.settimeout(4)
        super().setup()

    def do_GET(self):
        if self.path != "/ready":
            self.send_error(404)
            return
        self.send_response(204)
        self.end_headers()

    def do_POST(self):
        if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer " + TOKEN:
            self.send_error(403)
            return
        if self.server.requests >= self.request_limit:
            self.send_error(429)
            return
        self.server.requests += 1
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY or self.headers.get("Transfer-Encoding"):
                raise ValueError("invalid fixture body")
            data = json.dumps(self.reply(json.loads(self.rfile.read(size)), self.server.requests)).encode()
        except (AttributeError, TypeError, ValueError):
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    with HTTPServer(("127.0.0.1", 18763), Model) as server:
        server.requests = 0
        server.serve_forever()
