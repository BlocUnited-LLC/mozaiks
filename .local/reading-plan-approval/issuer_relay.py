"""Fixture HTTP handoff. Both listeners use the same issuer and an attested peer."""
import base64
import http.client
import ipaddress
import json
import re
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import urlsplit

ORIGIN = "http://127.0.0.1:18182"
ISSUER = ORIGIN + "/realms/native-fixture"
LIMIT = 1024 * 1024
PEER_PORT = 8080
HEADERS = {"accept", "authorization", "content-type", "cookie", "origin",
           "referer", "accept-language", "user-agent", "sec-fetch-site"}
RESPONSE_HEADERS = {"content-type", "location", "set-cookie", "cache-control", "pragma",
                    "content-security-policy", "x-frame-options", "x-content-type-options",
                    "access-control-allow-origin", "access-control-allow-credentials",
                    "access-control-allow-headers", "access-control-allow-methods",
                    "referrer-policy", "permissions-policy", "strict-transport-security"}


def request_allowed(method, path, *, registrar):
    url = urlsplit(path)
    if (method not in {"GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD"}
            or url.scheme or url.netloc or url.fragment or "\\" in path or "%" in url.path or
            any(part in {".", ".."} for part in url.path.split("/"))):
        return False
    if url.path.startswith(("/realms/native-fixture/", "/resources/")):
        return True
    return registrar and url.path.startswith("/admin/realms/native-fixture/clients") and (
        url.path == "/admin/realms/native-fixture/clients"
        or url.path.startswith("/admin/realms/native-fixture/clients/")
    )


def forward(address, request):
    method, path, headers, encoded = request
    target = ipaddress.IPv4Address(address)
    if not any(target in ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("identity peer must be an attested private IPv4 address")
    body = base64.b64decode(encoded, validate=True)
    if len(body) > LIMIT:
        raise ValueError("fixture request exceeds limit")
    safe = {name: value for name, value in headers if name.lower() in HEADERS}
    safe["Host"] = "127.0.0.1:18182"
    connection = http.client.HTTPConnection(str(target), PEER_PORT, timeout=5)
    try:
        connection.request(method, path, body=body or None, headers=safe)
        reply = connection.getresponse()
        data = reply.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("fixture response exceeds limit")
        return reply.status, [(k, v) for k, v in reply.getheaders() if k.lower() in RESPONSE_HEADERS], base64.b64encode(data).decode()
    finally:
        connection.close()


def handler(send, *, registrar):
    class Relay(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(8)
            super().setup()

        def relay(self):
            if (self.headers.get("Host") != "127.0.0.1:18182"
                    or not request_allowed(self.command, self.path, registrar=registrar)
                    or self.headers.get("Transfer-Encoding")):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 <= size <= LIMIT:
                    raise ValueError("invalid fixture body size")
                body = self.rfile.read(size)
                req = [self.command, self.path,
                       [(k, v) for k, v in self.headers.items() if k.lower() in HEADERS],
                       base64.b64encode(body).decode()]
                status, headers, encoded = send(req)
                data = base64.b64decode(encoded, validate=True)
                if len(data) > LIMIT:
                    raise ValueError("fixture response exceeds limit")
            except (ValueError, OSError, RuntimeError):
                self.send_error(502)
                return
            self.send_response(status)
            for key, value in headers:
                if key.lower() in RESPONSE_HEADERS:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_OPTIONS = relay

        def log_message(self, *_):
            pass

    return Relay


@contextmanager
def loopback(send, *, registrar):
    with HTTPServer(("127.0.0.1", 18182), handler(send, registrar=registrar)) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            yield
        finally:
            server.shutdown()
            worker.join(timeout=10)
            if worker.is_alive():
                raise RuntimeError("fixture relay failed to stop")


def host_forward(docker, *, preview_id, address):
    """Use only the supervisor's already-attested IDs with stdin, never a mounted socket."""
    from isolated_preview import ID

    if not ID.fullmatch(preview_id):
        raise ValueError("expected an exact preview container ID")
    target = str(ipaddress.IPv4Address(address))

    def send(request):
        response = docker(["exec", "-i", preview_id, "python", "-IB", "/tmp/issuer_relay.py",
                           "forward", target], input=json.dumps(request), timeout=12)
        return json.loads(response.stdout)

    return send


if __name__ == "__main__":
    import sys
    mode, address = sys.argv[1:]
    if mode == "forward":
        request = json.load(sys.stdin)
        if not request_allowed(request[0], request[1], registrar=True):
            raise SystemExit(1)
        print(json.dumps(forward(address, request)))
    elif mode == "preview":
        with HTTPServer(("127.0.0.1", 18182),
                        handler(lambda request: forward(address, request), registrar=False)) as server:
            server.serve_forever()
    else:
        raise SystemExit(1)
