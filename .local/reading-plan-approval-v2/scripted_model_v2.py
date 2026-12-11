"""Three scripted, sequential journeys served by the existing loopback transport."""

from http.server import HTTPServer
import json
import sys

from fixture_v2 import BOOKS, MODEL_REQUEST_LIMIT, plan_from_admitted_book
from scripted_model import MODEL, Model

A, B = BOOKS
JOURNEYS = (A, A, B)


def tool_turn(name, call_id, arguments):
    return {"role": "assistant", "content": None, "tool_calls": [{
        "id": call_id, "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments),
        },
    }]}


def reply_v2(body, index):
    if type(index) is not int or not 1 <= index <= MODEL_REQUEST_LIMIT:
        raise ValueError("synthetic request ceiling")
    journey, phase = divmod(index - 1, 3)
    book_id = JOURNEYS[journey]
    read_id = f"call_v2_read_{journey}"
    approval_id = f"call_v2_approval_{journey}"
    messages = body.get("messages")
    if (body.get("model") != MODEL or body.get("stream") not in (None, False)
            or not isinstance(messages, list) or not 1 <= len(messages) <= 18
            or any(not isinstance(message, dict) for message in messages)):
        raise ValueError("synthetic envelope mismatch")
    tools = body.get("tools") or []
    if sorted(tool.get("function", {}).get("name", "") for tool in tools) != ["approve_plan", "read_owned_book"]:
        raise ValueError("synthetic tool schema mismatch")

    if phase == 0:
        if messages[-1].get("role") != "user" or any(
            marker in json.dumps(messages, ensure_ascii=False) for marker in BOOKS.values()
        ) or any(message.get("role") == "tool" for message in messages):
            raise ValueError("book context must come from the read tool")
        assistant = tool_turn("read_owned_book", read_id, {"book_id": book_id})
    elif phase == 1:
        plan = plan_from_admitted_book(book_id, messages, read_id)
        assistant = tool_turn("approve_plan", approval_id, plan)
    else:
        if len(messages) < 4 or messages[-1].get("role") != "tool" or messages[-1].get("tool_call_id") != approval_id:
            raise ValueError("synthetic approval continuation mismatch")
        plan = plan_from_admitted_book(book_id, messages[:-2], read_id)
        if messages[-2] != tool_turn("approve_plan", approval_id, plan):
            raise ValueError("synthetic approval replay mismatch")
        assistant = {"role": "assistant", "content": json.dumps({"reading_plan": plan["proposal"]["reading_plan"]})}
    return {
        "id": f"reading_fixture_v2_{index}", "object": "chat.completion", "created": 1, "model": MODEL,
        "choices": [{"index": 0, "message": assistant,
                     "finish_reason": "tool_calls" if phase < 2 else "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


class ModelV2(Model):
    request_limit = MODEL_REQUEST_LIMIT
    def reply(self, body, index):
        response = reply_v2(body, index)
        self.server.admitted += 1
        return response

    def do_GET(self):
        if self.path == "/receipt":
            data = json.dumps({"requests": self.server.requests, "admitted": self.server.admitted}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path not in {"/count/0", "/count/3", "/count/6", "/count/9"}:
            super().do_GET()
            return
        expected = int(self.path.rsplit("/", 1)[1])
        self.send_response(204 if self.server.requests == expected else 409)
        self.end_headers()


class ModelPositive(ModelV2):
    request_limit = MODEL_REQUEST_LIMIT - 3

    def reply(self, body, index):
        # Keep the already-qualified A-confirm/B-confirm dialogue and omit
        # the first three requests reserved for the independent decline run.
        return super().reply(body, index + 3)


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--positive-only"]):
        raise ValueError("unknown scripted model fixture mode")
    model = ModelPositive if sys.argv[1:] else ModelV2
    with HTTPServer(("127.0.0.1", 18763), model) as server:
        server.requests = 0
        server.admitted = 0
        server.serve_forever()
