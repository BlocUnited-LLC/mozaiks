"""Fixed local endpoints for an operator-qualified Docker preview (stdlib only)."""

import hmac
import os
import select
import socket
import struct
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

MAX_BODY = 2_000_000
LENGTH = struct.Struct("!I")
REPLY = struct.Struct("!HBI")
JWKS_PATH = "/_mozaiks/preview-jwks"
FRONTEND_PORT = 3000


class PreviewHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != JWKS_PATH:
            self.send_error(404)
            return
        self.exchange(b"")  # A zero-length frame requests only the issuer's public verification keys.

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), self.server.local_bearer):
            self.send_error(401)
            return
        if self.headers.get("X-Mozaiks-Journey-Instance") != os.environ["MOZAIKS_JOURNEY_ALLOWANCE_ID"]:
            self.send_error(409)
            return
        values = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") or len(values) != 1 or not values[0].isascii()
                or not values[0].isdecimal() or len(values[0]) > 8 or not 0 < int(values[0]) <= MAX_BODY):
            self.send_error(400)
            return
        self.connection.settimeout(100)
        size = int(values[0])
        body = self.rfile.read(size)
        if len(body) != size:
            self.send_error(400)
            return
        self.exchange(body)

    def exchange(self, body):
        writer, reader = sys.stdout.buffer, sys.stdin.buffer
        try:
            writer.write(LENGTH.pack(len(body)) + body)
            writer.flush()
            status, stream, size = REPLY.unpack(reader.read(REPLY.size))
            if not 200 <= status <= 599 or stream not in (0, 1) or size > MAX_BODY:
                raise ValueError("Invalid response frame")
            data = reader.read(size)
            if len(data) != size:
                raise EOFError
        except (OSError, EOFError, ValueError, struct.error):
            self.send_error(503)
            return
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        self.wfile.write(data)


def model(port):
    with HTTPServer(("127.0.0.1", port), PreviewHandler) as server:
        server.local_bearer = ("Bearer " + os.environ["JOURNEY_GATEWAY_TOKEN"]).encode()
        sys.stdout.buffer.write(b"R")
        sys.stdout.buffer.flush()
        server.serve_forever()


def browser():
    # One incoming Studio browser connection. Both the port and destination
    # are fixed inside this networkless container, including WebSocket upgrades.
    with socket.create_connection(("127.0.0.1", FRONTEND_PORT), timeout=5) as app:
        app.settimeout(None)
        sources = [sys.stdin.fileno(), app]
        while sources:
            readable, _, _ = select.select(sources, [], [])
            if app in readable:
                data = app.recv(65_536)
                if not data:
                    break
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
            if sys.stdin.fileno() in readable:
                data = os.read(sys.stdin.fileno(), 65_536)
                if data:
                    app.sendall(data)
                else:
                    app.shutdown(socket.SHUT_WR)
                    sources.remove(sys.stdin.fileno())


if __name__ == "__main__":
    if sys.argv[1] == "model":
        model(int(sys.argv[2]))
    elif sys.argv[1] == "browser":
        browser()
