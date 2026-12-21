"""Test-owned loopback providers for OSS facade wiring, not hosted acceptance.

Only connector absence is an IO double. Real generated clients use their documented
environment setup and make HTTP requests to a loopback server with synthetic keys.
The normal module loader, action authorization and runtime observer remain intact.
The production smoke's environment allowlist is unchanged.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

PACKS = frozenset({"mozaiks_cloud", "mozaikspay"})
FIXTURE_KEY = "local-pack-fixture-only"
CLOUD_PREFIX = "/api/mozaiks-cloud/v1"
PAY_PREFIX = "/api/mozaikspay/v1"
REVIEW_ID = "d" * 64
DEPLOYMENT_KEY = uuid4().hex
CLOUD_ROUTES = {
    "operations": r"/operations/([^/]+)",
    "endpoints": r"/apps/([^/]+)/endpoints",
    "health": r"/deployments/([^/]+)/health",
    "verification": r"/domains/([^/]+)/verification",
    "instructions": r"/domains/([^/]+)/instructions",
    "domain": r"/domains/([^/]+)",
}


def _response(pack_id, path, query):
    if pack_id == "mozaikspay":
        if path == PAY_PREFIX + "/subscription/status" and query.get("user_id"):
            return "subscription", {"success": True, "found": True, "plan_id": "free",
                                    "plan_name": "Fixture free plan", "status": "active", "on_free_plan": True}
        if path == "/api/me/usage" and query.get("limit"):
            return "usage", {"success": True, "total_tokens": 3, "records": []}
        return None
    for route, pattern in CLOUD_ROUTES.items():
        matched = re.fullmatch(CLOUD_PREFIX + pattern, path)
        if matched:
            identifier = matched.group(1)
            bodies = {
                "operations": {"operation_id": identifier, "status": "succeeded"},
                "endpoints": {"app_id": identifier, "endpoints": []},
                "health": {"deployment_id": identifier, "status": "healthy"},
                "verification": {"binding_id": identifier, "verified": True},
                "instructions": {"binding_id": identifier, "records": []},
                "domain": {"binding_id": identifier, "status": "active", "dns_status": "verified", "tls_status": "active"},
            }
            return route, {"success": True, **bodies[route]}
    return None


def subscriber_fixture(role: str) -> str:
    """Give the authorized smoke actor a real pending decision in the loopback provider."""
    import yaml

    from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import SCHEMA_VERSION

    decision = {"review_id": REVIEW_ID, "version": 1, "action": "consent"}
    return yaml.safe_dump({"schema_version": SCHEMA_VERSION, "fixtures": [{
        "action": "decide_subscription_change", "roles": [role], "setup": [],
        "params": [{"field": key, "source": "literal", "value_json": json.dumps(value)}
                   for key, value in decision.items()],
    }]})


def _billing_response(app_id, path, payload, proof):
    from mozaiksai.core.billing.subscriber_authority import verify_subscriber_proof

    if path == PAY_PREFIX + "/subscription/catalog" and payload == {} and not proof:
        return "catalog", {"success": True, "app_id": app_id, "revision": 0, "live": None}
    operation = path.removeprefix(PAY_PREFIX + "/subscription/")
    if operation not in {"review", "decision"} or not verify_subscriber_proof(
        proof, key=DEPLOYMENT_KEY, app_id=app_id, operation=operation, payload=payload,
    ):
        return None
    if payload.get("review_id", REVIEW_ID) != REVIEW_ID:
        return None
    if operation == "decision" and (
        payload.get("review_id") != REVIEW_ID or payload.get("version") != 1 or payload.get("action") != "consent"
    ):
        return None
    review = {"review_id": REVIEW_ID, "version": 1, "subject": "Upcoming renewal", "body": "Review terms",
              "deadline": "2027-02-01T00:00:00Z", "renewal_at": "2027-02-02T00:00:00Z",
              "status": "consent_required", "can_consent": True}
    if operation == "decision":
        review.update(version=2, status="accepted", can_consent=False)
    return operation, {"success": True, "reviews": [review]}


def _loopback_tls(directory: Path) -> ssl.SSLContext:
    """Trust a temporary loopback-only certificate in this fixture child, never disable TLS validation."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Loopback test provider")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_file = directory / "loopback.pem"
    key_file = directory / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    key_file.unlink()
    os.environ["SSL_CERT_FILE"] = str(cert_file)
    return context


def _server(pack_id, calls, app_id, tls):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            self.respond(url, _response(pack_id, url.path, parse_qs(url.query)))

        def do_POST(self):
            url = urlsplit(self.path)
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            proof = self.headers.get("X-Mozaiks-Subscriber-Proof")
            self.respond(url, _billing_response(app_id, url.path, payload, proof) if pack_id == "mozaikspay" else None)

        def respond(self, url, response):
            bearer = self.headers.get("Authorization", "")
            runtime_usage = url.path == "/api/me/usage"
            credential_ok = (bearer.startswith("Bearer smoke-") if runtime_usage
                             else bearer == "Bearer " + FIXTURE_KEY)
            expected_header = "X-MozaiksCloud-Api-Version" if pack_id == "mozaiks_cloud" else "X-MozaiksPay-Contract-Version"
            expected_version = "mozaiks.cloud.v1" if pack_id == "mozaiks_cloud" else "mozaiks.provider_api_contract.v1"
            version_ok = self.headers.get(expected_header) == expected_version
            accepted = bool(response and credential_ok and version_ok)
            calls.append({"method": self.command, "path": url.path,
                          "route": response[0] if response else "unknown", "accepted": accepted,
                          "credential_kind": "forwarded_user" if runtime_usage else "synthetic_provider"})
            body = response[1] if accepted else {"success": False, "error": "unexpected fixture request"}
            encoded = json.dumps(body).encode("utf-8")
            self.send_response(200 if accepted else 400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if tls:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


async def run_provider_probe(app_root: Path, *, mongo_uri: str, pack_id: str, mode: str) -> dict[str, Any]:
    """Run one trusted-fixture observer in a sanitized child, with explicit dependency fixtures."""
    from motor.motor_asyncio import AsyncIOMotorClient

    from factory_app.workflows.AppGenerator.tools import app_runtime_smoke as smoke

    assert pack_id in PACKS and mode in {"smoke", "sweep"}
    database = f"{smoke._SMOKE_DATABASE_PREFIX}provider_{uuid4().hex[:16]}"
    request = {"app_root": str(app_root), "mongo_uri": mongo_uri, "database_name": database,
               "pack_id": pack_id, "mode": mode}
    env = smoke.child_environment()
    env["PYTHONPATH"] = os.pathsep.join([str(Path(__file__).resolve().parents[1]), env["PYTHONPATH"]])
    env["USERPROFILE" if os.name == "nt" else "HOME"] = str(app_root.parent)
    client = AsyncIOMotorClient(mongo_uri, serverSelectionTimeoutMS=2000)
    try:
        result = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-m", "tests.pack_proof_provider_fixture"],
            input=json.dumps(request), capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(app_root.parent), env=env, timeout=300,
        )
    finally:
        await client.drop_database(database)
        client.close()
    events = smoke._events(result.stdout)
    assert result.returncode == 0 and any(row.get("event") == "done" for row in events), result.stderr[-3000:]
    receipt = next(row for row in events if row.get("event") == "provider_fixture")
    expected = set(CLOUD_ROUTES) if pack_id == "mozaiks_cloud" else {"subscription", "usage", "review"}
    if pack_id == "mozaikspay":
        # Both modes read the live catalog: the sweep through public list_plans,
        # the role smoke through get_my_subscription, which names the member's
        # own plan from it. The role smoke also drives a validated decision with
        # fixture inputs and must submit it exactly once.
        expected.add("catalog")
        if mode == "smoke":
            expected.add("decision")
        assert sum(row["route"] == "decision" for row in receipt["calls"]) == int(mode == "smoke"), receipt
    assert {row["route"] for row in receipt["calls"]} == expected, receipt
    assert all(row["accepted"] for row in receipt["calls"]), receipt
    return {"results": [{key: value for key, value in row.items() if key != "event"}
                        for row in events if row.get("event") == "outcome"],
            "skipped_reason": None, "provider_fixture": receipt}


def _main(directory: Path):
    request = json.loads(sys.stdin.read())
    pack_id = request["pack_id"]
    assert pack_id in PACKS and request["mode"] in {"smoke", "sweep"}
    calls: list[dict[str, Any]] = []
    app_id = json.loads((Path(request["app_root"]) / "app.json").read_text(encoding="utf-8"))["appId"]
    tls = _loopback_tls(directory) if pack_id == "mozaikspay" else None
    server, thread = _server(pack_id, calls, app_id, tls)
    base = f"{'https' if tls else 'http'}://127.0.0.1:{server.server_port}"
    if pack_id == "mozaiks_cloud":
        os.environ.update(MOZAIKS_CLOUD_API_BASE=base, MOZAIKS_CLOUD_API_KEY=FIXTURE_KEY)
    else:
        os.environ.update(MOZAIKSPAY_API_BASE=base, MOZAIKSPAY_API_KEY=FIXTURE_KEY,
                          MOZAIKS_APP_URL=base, INTERNAL_API_KEY=DEPLOYMENT_KEY)
    initial_environment = set(os.environ)
    from factory_app.workflows.AppGenerator.tools import app_runtime_smoke as smoke
    from tests.pack_proof_action_sweep import _sweep

    async def absent_connector(_store, *, scope, scope_id, service):
        assert scope == "app" and scope_id == app_id and service == pack_id
        return None

    channel = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    sys.stdout = sys.stderr

    def emit(event, **data):
        channel.write(smoke._EVENT_PREFIX + json.dumps({"event": event, **data}, default=str) + "\n")
        channel.flush()

    try:
        with patch("mozaiksai.core.data.persistence.connector_store.ConnectorStore.get", absent_connector):
            runner = smoke._child_run if request["mode"] == "smoke" else _sweep
            asyncio.run(runner(request, emit, initial_environment))
        emit("provider_fixture", mode="loopback_https" if tls else "loopback_http", connector_metadata="absent_io_double",
             real_provider_verified=False, calls=calls)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        channel.close()
    return 0


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        raise SystemExit(_main(Path(directory)))
