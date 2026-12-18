"""Public verification material for a single offline, authenticated candidate run."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

from mozaiksai.core.sandbox import preview_runtime
from mozaiksai.core.sandbox._journey_preview_worker import JWKS_PATH

ISSUER = "https://preview-validation.invalid"
AUDIENCE = "mozaiks-preview-api"
CLIENT_ID = "mozaiks-preview-browser"
KEY_ID = "validation"


def validate_key(modulus: str) -> None:
    """Accept only the canonical unpadded encoding of an odd 2048-bit RSA modulus."""
    if type(modulus) is str and re.fullmatch(r"[a-zA-Z0-9_-]{342}", modulus):
        raw = base64.urlsafe_b64decode(modulus + "==")
        if raw[0] & 128 and raw[-1] & 1 and base64.urlsafe_b64encode(raw).decode().rstrip("=") == modulus:
            return
    raise ValueError("Invalid sealed preview verification key")


def run(modulus: str) -> int:
    """Run in the pinned image only. The issuer's signing key stays with the test host."""
    validate_key(modulus)
    root = Path("/workspace/app")
    if json.loads((root / "app.json").read_bytes()).get("authRequired") is not True:
        raise ValueError("An authenticated sealed app is required")
    document = json.dumps({"keys": [{
        "kid": KEY_ID, "kty": "RSA", "use": "sig", "alg": "RS256", "e": "AQAB", "n": modulus,
    }]}).encode()

    class PublicKeys(BaseHTTPRequestHandler):
        timeout = 2

        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            if self.path != JWKS_PATH:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(document)))
            self.end_headers()
            self.wfile.write(document)

    # Only the normal shell and platform processes run against the app. Their
    # auth configuration is fixed here, never supplied by the app or operator.
    with HTTPServer(("127.0.0.1", 0), PublicKeys) as server:
        for name in tuple(os.environ):
            if name.startswith(("AUTH_", "VITE_OIDC_", "MOZAIKS_OIDC_")):
                del os.environ[name]
        os.environ.update(
            AUTH_ENABLED="true", AUTH_PROVIDER="jwt", AUTH_ALGORITHMS="RS256",
            AUTH_ISSUER=ISSUER, AUTH_AUDIENCE=AUDIENCE,
            AUTH_JWKS_URL=f"http://127.0.0.1:{server.server_port}{JWKS_PATH}",
            VITE_OIDC_AUTHORITY=ISSUER, VITE_OIDC_CLIENT_ID=CLIENT_ID,
        )
        listener = Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            return preview_runtime.run_runtime(app_root=root, preview_url="http://127.0.0.1:3000")
        finally:
            server.shutdown()
            listener.join()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Expected one sealed preview verification key")
    raise SystemExit(run(sys.argv[1]))
