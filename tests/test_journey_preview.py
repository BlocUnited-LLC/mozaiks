"""Credentialless qualification of the generated-app route to Studio's Luna allowance."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from mozaiksai.core.sandbox import journey_preview as route
from scripts import journey_provider_meter as meter
from tests import test_journey_luna_responses as luna
from tests.test_journey_luna_responses import only_loopback  # noqa: F401 (pytest fixture)


@pytest.mark.asyncio
async def test_preview_relay_waits_for_full_metered_response(monkeypatch):
    from mozaiksai.core.adapters.llm_fallback import DEFAULT_MODEL_CALL_TIMEOUT_SECONDS

    stdout = asyncio.StreamReader()
    stdout.feed_data(b"R" + route.LENGTH.pack(2) + b"{}")
    stdout.feed_eof()
    writes = []
    waits = []

    @asynccontextmanager
    async def fake_worker(*args):
        yield SimpleNamespace(stdout=stdout, stdin=SimpleNamespace(write=writes.append, drain=AsyncMock()))

    def provider(request):
        waits.append(request.extensions["timeout"])
        return httpx.Response(200, content=b"reply")

    client = httpx.AsyncClient
    monkeypatch.setattr(route, "_exec", fake_worker)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(provider), **kw))
    ready = asyncio.get_running_loop().create_future()
    await route.PreviewChannel("offline", 1234).serve_model("http://test", "local", "grant", ready)
    assert ready.result() is None and writes == [route.REPLY.pack(200, 0, 5) + b"reply"]
    assert waits[0]["read"] == DEFAULT_MODEL_CALL_TIMEOUT_SECONDS > meter.PROVIDER_TIMEOUT_SECONDS
    assert waits[0]["connect"] == 10


@pytest.mark.asyncio
async def test_gateway_identity_never_spends_and_a_replacement_rejects_old_previews(monkeypatch, tmp_path):
    for label in ("first", "second"):
        app = luna.launch_cli(monkeypatch, tmp_path / label, luna.RESERVE)
        gateway = app.routes[0].endpoint.__self__
        try:
            async with luna.loopback(app) as origin:
                luna.worker_environment(monkeypatch, origin, gateway.instance)
                instance = await route.gateway_instance()
                async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
                    assert (await client.get("/_mozaiks/journey")).status_code == 401
                    if label == "first":
                        first = instance
                    else:
                        assert instance != first
                        response = await client.post("/v1/responses", json=luna.request_body(),
                                                     headers={**luna.HEADERS, "X-Mozaiks-Journey-Instance": first})
                        assert response.status_code == 409
                assert luna.rows(tmp_path / label) == []
        finally:
            await gateway.client.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("only_loopback")
async def test_running_studio_cannot_adopt_a_replacement_grant(monkeypatch, tmp_path):
    from openai import ConflictError
    from openai._base_client import BaseClient

    from mozaiksai.core.capabilities.simple_llm import SimpleLLMCapabilityService
    from mozaiksai.core.sandbox.preview_sessions import ArtifactPreviewSessionManager
    from mozaiksai.core.sandbox.preview_store import MongoPreviewStore
    from mozaiksai.core.tokens.guard import TokenUsageGuard
    from tests.helpers.preview_mongo import FakePreviewDatabase

    first = luna.launch_cli(monkeypatch, tmp_path / "original", luna.RESERVE + luna.SETTLED)
    second = luna.launch_cli(monkeypatch, tmp_path / "separate", luna.RESERVE)
    old, replacement = (app.routes[0].endpoint.__self__ for app in (first, second))
    selected = [first]
    upstream = FastAPI()
    visits = []

    @upstream.post("/v1/responses")
    async def respond():
        visits.append(1)
        return JSONResponse(luna.completed())

    async def listener(scope, receive, send):
        await selected[0](scope, receive, send)

    service = SimpleLLMCapabilityService()
    monkeypatch.setattr(TokenUsageGuard, "check_or_raise", AsyncMock())
    monkeypatch.setattr(BaseClient, "_calculate_retry_timeout", lambda *a, **kw: 0)
    try:
        async with luna.loopback(upstream) as origin, luna.loopback(listener) as gateway:
            monkeypatch.setattr(meter, "UPSTREAM_ORIGIN", origin)
            luna.worker_environment(monkeypatch, gateway, old.instance)
            assert (await (await luna.factory_agent(monkeypatch, "genesis")).ask("build")).body == "ok"
            selected[0] = second  # same listener, port, local token, model and ceiling
            with pytest.raises(ConflictError):
                await (await luna.factory_agent(monkeypatch, "refinement")).ask("edit")
            profile = {"api_type": "openai", "api_key": luna.LOCAL, "model": "gpt-6-luna",
                       "use_responses_api": True, "reasoning": {"effort": "medium"}}
            with pytest.raises((httpx.HTTPStatusError, RuntimeError)):
                await service.generate_chat_completion(messages=[{"role": "user", "content": "ask"}],
                      app_id="fixture", user_id="fixture", llm_config={"config_list": [profile]})
            store = MongoPreviewStore(FakePreviewDatabase())
            manager = ArtifactPreviewSessionManager(provider_resolver=lambda: ("docker", AsyncMock()), store=store)
            with pytest.raises(httpx.HTTPStatusError) as denied:
                await manager.create_or_reuse("new-artifact", app_id="studio", user_id="owner", target_app_id="app",
                                              build_registry_id="same-build")
            assert denied.value.response.status_code == 409 and await store.list() == []
            async with httpx.AsyncClient(trust_env=False) as raw:
                assert (await raw.post(gateway + "/v1/responses", headers=luna.HEADERS, json=luna.request_body())).status_code == 409
            assert visits == [1] and luna.rows(tmp_path / "separate") == []
    finally:
        await service.aclose()
        await old.client.aclose()
        await replacement.client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["absent", "cancelled", "unknown"])
async def test_manager_releases_only_a_confirmed_empty_qualification(monkeypatch, result):
    from mozaiksai.core.sandbox.preview_sessions import ArtifactPreviewSessionManager
    from mozaiksai.core.sandbox.preview_store import MongoPreviewStore
    from tests.helpers.preview_mongo import FakePreviewDatabase

    store = MongoPreviewStore(FakePreviewDatabase())
    adapter = AsyncMock()
    monkeypatch.setenv("MOZAIKS_JOURNEY_GATEWAY_BASE_URL", "http://127.0.0.1:50000/v1")
    monkeypatch.setattr(route, "gateway_instance", AsyncMock(return_value="1" * 64))
    error = {"absent": route.EmptyAllocation(), "cancelled": route.EmptyAllocationCancelled(),
             "unknown": RuntimeError("Docker create unconfirmed")}[result]
    adapter.create_session.side_effect = error
    manager = ArtifactPreviewSessionManager(provider_resolver=lambda: ("docker", adapter), store=store)
    with pytest.raises(type(error)):
        await manager.create_or_reuse("artifact", app_id="studio", user_id="owner", target_app_id="app", build_registry_id="build")
    entries = await store.list()
    assert [entry["phase"] for entry in entries] == (["provisioning"] if result == "unknown" else [])


@pytest.mark.asyncio
async def test_qualification_refuses_host_secret_forwarding_and_other_providers(monkeypatch):
    from mozaiksai.core.sandbox.preview_sessions import resolve_preview_provider

    monkeypatch.setenv("MOZAIKS_JOURNEY_GATEWAY_BASE_URL", "http://127.0.0.1:19191/v1")
    monkeypatch.setenv("MOZAIKS_PREVIEW_PROVIDER", "e2b")
    with pytest.raises(ValueError, match="local Docker"):
        resolve_preview_provider()
    docker = AsyncMock()
    with pytest.raises(ValueError, match="public preview settings"):
        await route.JourneyPreviews(docker).create(
            image="sha256:" + "a" * 64, ttl=60, metadata={"manager_sandbox_id": "b" * 32},
            envs={"OPENAI_API_KEY": "fixture-only"},
        )
    docker.assert_not_awaited()
    assert not route.is_handle("normal-docker-id")
    with pytest.raises(ValueError):
        route.allocation_handle("other")


@pytest.mark.parametrize("settings", [
    {"AUTH_ISSUER": "https://example.invalid"},
    {"AUTH_ISSUER": "http://127.0.0.1:8800/realms/test", "AUTH_JWKS_URL": "http://127.0.0.1:8801/.well-known/jwks.json"},
    {"AUTH_ISSUER": "http://127.0.0.1:8800/realms/test", "AUTH_JWKS_URL": "http://127.0.0.1:8800/admin"},
])
def test_issuer_requires_the_canonical_local_public_key_endpoint(settings):
    with pytest.raises(ValueError):
        route._issuer_keys(settings)


@pytest.mark.asyncio
@pytest.mark.usefixtures("only_loopback")
async def test_preview_reads_current_public_signing_fields_from_its_issuer():
    app = FastAPI()
    kids = iter(["first", "rotated"])

    @app.get("/realms/demo/protocol/openid-connect/certs")
    async def keys(request: Request):
        assert "authorization" not in request.headers and "cookie" not in request.headers
        return {"keys": [{"kty": "RSA", "kid": next(kids), "use": "sig", "n": "AQAB", "e": "AQAB",
                          "unknown_field": "must-stay-at-issuer"}, {"kty": "oct", "kid": "skip"}]}

    async with luna.loopback(app) as url:
        issuer = url + "/realms/demo"
        source = route._issuer_keys({"AUTH_ISSUER": issuer, "AUTH_JWKS_URL": issuer + "/protocol/openid-connect/certs"})
        for kid in ("first", "rotated"):
            status, stream, data = await route._public_keys(source)
            assert status == 200 and not stream
            assert json.loads(data) == {"keys": [{"kty": "RSA", "kid": kid, "n": "AQAB", "e": "AQAB"}]}


@pytest.mark.asyncio
async def test_preview_store_keeps_ordinary_and_distinct_journeys_separate():
    from mozaiksai.core.sandbox.preview_store import MongoPreviewStore
    from tests.helpers.preview_mongo import FakePreviewDatabase

    store = MongoPreviewStore(FakePreviewDatabase())
    first = {"app_id": "studio", "user_id": "owner", "artifact_id": "draft", "target_app_id": "app",
             "build_registry_id": "build", "provider": "docker", "journey_instance": "1" * 64}
    limits = dict(max_sessions=3, max_owner_sessions=3, max_pending=2, queue_seconds=30, ttl_seconds=90)
    record = await store.reserve(first, **limits)
    for override in ({"journey_instance": "2" * 64}, {}, {"provider": "e2b", "journey_instance": "1" * 64}):
        identity = {k: v for k, v in first.items() if k != "journey_instance"} | override
        with pytest.raises(ValueError):
            await store.reserve(identity, **limits)
    assert (await store.reserve(first, **limits))["sandbox_id"] == record["sandbox_id"]


@pytest.mark.asyncio
async def test_failed_startup_reaps_only_the_qualified_allocation(monkeypatch):
    handle = "mz-journey-" + "1" * 32
    calls = []

    async def docker(args, **kw):
        calls.append(args)
        if args[1:3] == ["image", "inspect"]:
            return 0, "sandbox 0\nPATH\n", ""
        if args[1] == "ps":
            assert "name=^/" + handle + "(-origin)?$" in args and "label=mozaiks.journey.preview=" + handle in args
            return 0, "" if any(call[1] == "stop" for call in calls) else "fixture-container", ""
        return 0, "", ""

    monkeypatch.setattr(route, "gateway_instance", AsyncMock(return_value="a" * 64))
    monkeypatch.setattr(route, "_gateway", lambda: ("http://127.0.0.1:8686/v1", "fixture-studio-only", 16))
    monkeypatch.setattr(route.PreviewChannel, "start", AsyncMock(side_effect=RuntimeError("fixture interrupted")))
    previews = route.JourneyPreviews(docker)
    with pytest.raises(route.EmptyAllocation, match="resources were removed"):
        await previews.create(image="sha256:" + "0" * 64, metadata={"manager_sandbox_id": "1" * 32,
                              "journey_instance": "a" * 64}, envs={}, ttl=60)
    [launch] = [call for call in calls if call[1] == "run"]
    assert "--network=none" in launch and "-p" not in launch and "-v" not in launch
    assert all("fixture-studio-only" not in arg for arg in launch)
    assert sum(call[:2] == ["docker", "stop"] for call in calls) == 1 and not previews.channels



def _app_artifact(tmp_path):
    from factory_app.workflows.AgentGenerator.tools.workflow_converter import (
        promote_generated_workflow,
    )
    from factory_app.workflows.AppGenerator.tools.render_auth_scaffold import (
        materialize_auth_scaffold,
    )

    root = Path(__file__).resolve().parents[1] / "examples/canonical-apps/research-ops"
    files = {p.relative_to(root / "app").as_posix(): p.read_text("utf-8")
             for p in (root / "app").rglob("*") if p.is_file() and "__pycache__" not in p.parts}
    manifest = json.loads(files["app.json"])
    manifest["authRequired"] = True
    files["app.json"] = json.dumps(manifest)
    files.update(materialize_auth_scaffold(files, data_contract=json.loads(files["data/contract.json"])))
    workflows = tmp_path / "workflows"
    promote_generated_workflow(root / "workflows/ResearchWorkflow", workflows)
    files.update({p.relative_to(tmp_path).as_posix(): p.read_text("utf-8") for p in workflows.rglob("*") if p.is_file()})
    return files


def _preview_identity(monkeypatch, issuer):
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": "fixture", "alg": "RS256", "use": "sig"}
    for name, value in {
        "AUTH_ISSUER": issuer, "AUTH_JWKS_URL": issuer + "/protocol/openid-connect/certs", "AUTH_AUDIENCE": "research-api",
        "AUTH_ACCESS_TOKEN_TYPE_CLAIM": "typ", "AUTH_ACCESS_TOKEN_TYPE_VALUE": "Bearer",
        "VITE_OIDC_AUTHORITY": issuer, "VITE_OIDC_CLIENT_ID": "research-browser",
    }.items():
        monkeypatch.setenv("MOZAIKS_PREVIEW_ENV_" + name, value)
    now = int(time.time())
    claims = {"iss": issuer, "aud": "research-api", "sub": "reader", "app_id": "research-ops", "typ": "Bearer",
              "iat": now, "exp": now + 600, "scope": "user", "email": "reader@example.invalid"}
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "fixture"})
    return token, json.dumps({"keys": [public]})


def _managed_socket(proxy_port, url):
    import socket
    import struct

    address = urlsplit(url)
    with socket.create_connection(("127.0.0.1", proxy_port), timeout=12) as sock:
        def read(count):
            data = bytearray()
            while len(data) < count:
                part = sock.recv(count - len(data))
                if not part:
                    raise ConnectionError("Qualified browser connection closed")
                data.extend(part)
            return bytes(data)
        sock.sendall(b"\x05\x01\x00")
        assert read(2) == b"\x05\x00"
        host = address.hostname.encode("ascii")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host + struct.pack("!H", address.port))
        if read(10)[1] != 0:
            raise PermissionError("Destination outside this preview")
        return sock.dup()


class _ManagedClient:
    def __init__(self):
        self.proxies = {}

    async def send(self, method, url, *, headers=None, json=None):
        from http.client import HTTPConnection

        def request():
            dest = urlsplit(url)
            http = HTTPConnection(dest.hostname, dest.port, timeout=18)
            http.sock = _managed_socket(self.proxies[dest.netloc], url)
            try:
                body = __import__("json").dumps(json).encode() if json is not None else None
                http.request(method, dest.path or "/", body=body, headers={"Content-Type": "application/json", **(headers or {})})
                response = http.getresponse()
                return httpx.Response(response.status, content=response.read(), headers=response.getheaders())
            finally:
                http.close()
        return await asyncio.to_thread(request)

    async def get(self, url):
        return await self.send("GET", url)

    async def post(self, url, **kwargs):
        return await self.send("POST", url, **kwargs)


async def _inside(adapter, handle, source, *, payload=b""):
    code, out, err = await adapter._run(["docker", "exec", "-i", handle, "python3", "-IB", "-c", source],
                                        input_data=payload, timeout=30)
    assert code == 0, err
    return out.strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_fourth", [True, False], ids=["outage", "insufficient-remaining"])
@pytest.mark.usefixtures("only_loopback")
@pytest.mark.skipif(not os.getenv("MOZAIKS_QUALIFICATION_TEST_IMAGE"), reason="requires a pinned local preview image")
async def test_studio_generated_workflow_and_edit_share_one_isolated_allowance(monkeypatch, tmp_path, allow_fourth):
    import websockets
    from openai import RateLimitError
    from openai._base_client import BaseClient

    from mozaiksai.core.adapters.docker_sandbox import DockerSandboxAdapter
    from mozaiksai.core.auth import UserPrincipal, require_user_scope
    from mozaiksai.core.sandbox.preview_sessions import ArtifactPreviewSessionManager
    from mozaiksai.core.sandbox.preview_store import MongoPreviewStore
    from mozaiksai.core.tokens.guard import TokenUsageGuard
    from mozaiksai.hosts.routers import sandbox
    from tests.helpers.preview_mongo import FakePreviewDatabase

    image = os.environ["MOZAIKS_QUALIFICATION_TEST_IMAGE"]
    assert route._DIGEST.fullmatch(image)
    monkeypatch.setenv("SANDBOX_TEMPLATE", image)
    monkeypatch.setenv("MOZAIKS_PREVIEW_PROVIDER", "docker")
    for k in tuple(os.environ):
        if k.startswith("MOZAIKS_PREVIEW_ENV_"):
            monkeypatch.delenv(k)
    files = _app_artifact(tmp_path)
    adapter = DockerSandboxAdapter(image=image)
    manager = ArtifactPreviewSessionManager(provider_resolver=lambda: ("docker", adapter),
                                           store=MongoPreviewStore(FakePreviewDatabase()))
    monkeypatch.setattr(sandbox, "get_artifact_preview_sessions", lambda: manager)
    user = UserPrincipal(user_id="fixture-owner", email=None, name=None, app_id="studio", roles=[], scopes=[], raw_claims={})
    studio = FastAPI()
    studio.dependency_overrides[require_user_scope] = lambda: user

    async def resolve_artifact(principal, artifact_id, registry_id):
        assert principal == user and registry_id == "build"
        return "research-ops", files

    studio.include_router(sandbox.create_sandbox_router(resolve_scope=lambda p: (p.app_id, p.user_id),
                          resolve_build=AsyncMock(return_value="research-ops"), resolve_artifact=resolve_artifact))
    journal = tmp_path / "one.jsonl"
    budget = luna.RESERVE + 3 * luna.SETTLED - (0 if allow_fourth else 1)
    expected_sends = 4 if allow_fourth else 3
    gate_app = luna.launch_cli(monkeypatch, journal, budget)
    gate = gate_app.routes[0].endpoint.__self__
    fake = FastAPI()
    received, arrivals = [], []
    active = []
    issuer_app = FastAPI()
    jwks_reads = []

    @issuer_app.get("/realms/fixture/protocol/openid-connect/certs")
    async def public_keys(request: Request):
        assert "authorization" not in request.headers
        jwks_reads.append(1)
        return Response(public_jwks, media_type="application/json")

    @fake.post("/v1/responses")
    async def provider(request: Request):
        assert request.headers["authorization"] == "Bearer " + luna.UPSTREAM
        request_body = await request.json()
        record = luna.rows(journal)[-1]
        assert record["phase"] == "attempt" and record["committed_nusd"] <= budget
        received.append(request_body)
        if len(received) == 4:
            return JSONResponse({"error": {"message": "synthetic busy"}}, status_code=503)
        body = luna.completed('{"summary":"Source verified."}' if request_body.get("text", {}).get("format") else "ok")
        if request_body.get("stream"):
            return Response(luna.sse(luna.events(body)), media_type="text/event-stream")
        return JSONResponse(body)

    @gate_app.middleware("http")
    async def count(request, call_next):
        if request.url.path == "/v1/responses":
            arrivals.append(request.headers.get("x-mozaiks-journey-instance"))
        return await call_next(request)

    monkeypatch.setattr(BaseClient, "_calculate_retry_timeout", lambda *a, **kw: 0)
    browser = _ManagedClient()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=studio), base_url="http://studio.invalid") as client:
        try:
            async with (luna.loopback(fake) as upstream, luna.loopback(gate_app) as gateway,
                        luna.loopback(issuer_app) as issuer):
                from types import SimpleNamespace

                from mozaiksai.core.sandbox import preview_sessions
                app_token, public_jwks = _preview_identity(monkeypatch, issuer + "/realms/fixture")
                registry = SimpleNamespace(issuer=issuer + "/realms/fixture", register=AsyncMock(return_value={}), remove=AsyncMock())
                monkeypatch.setattr(preview_sessions, "keycloak_preview_registration_configured", lambda: True)
                monkeypatch.setattr(preview_sessions, "resolve_keycloak_preview_registrar", lambda: registry)
                monkeypatch.setattr(meter, "UPSTREAM_ORIGIN", upstream)
                luna.worker_environment(monkeypatch, gateway, gate.instance)
                # The Factory test substitutes a local wallet fixture. The gateway's durable allowance is real.
                monkeypatch.setattr(TokenUsageGuard, "check_or_raise", AsyncMock())
                build = await luna.factory_agent(monkeypatch, "genesis")
                assert (await build.ask("build")).body == "ok"
                for artifact in ("first", "second"):
                    response = await client.post(f"/api/artifacts/{artifact}/sandbox", params={"build_registry_id": "build"})
                    assert response.status_code == 200, response.text
                    sid = response.json()["sandboxId"]
                    active.append(sid)
                first, second = (route.allocation_handle(sid) for sid in active)
                env_probe = """import os,json,pathlib
print(json.dumps({'key':os.environ['JOURNEY_GATEWAY_TOKEN'],'host_key':'JOURNEY_UPSTREAM_OPENAI_API_KEY' in os.environ,
'default_route':any(l.split()[1]=='00000000' for l in pathlib.Path('/proc/net/route').read_text().splitlines()[1:])}))"""
                a, b = [json.loads(await _inside(adapter, h, env_probe)) for h in (first, second)]
                assert a["key"] != b["key"] and not {a["key"], b["key"]} & {luna.LOCAL, luna.UPSTREAM}
                assert not any(x["host_key"] or x["default_route"] for x in (a, b))

                for handle in (first, second):
                    info = await adapter._journeys._command("inspect", "--format",
                            "{{.HostConfig.NetworkMode}} {{len .NetworkSettings.Ports}} {{len .Mounts}}", handle)
                    assert info == "none 0 0"
                    from scripts.journey_preview_browser import browser_endpoints
                    origin, proxy = await asyncio.to_thread(browser_endpoints, handle.removeprefix("mz-journey-"))
                    browser.proxies[urlsplit(origin).netloc] = urlsplit(proxy).port
                    assert origin == await adapter.get_preview_url(session_id=handle, port=3000)
                    with pytest.raises(PermissionError):
                        await asyncio.to_thread(_managed_socket, urlsplit(proxy).port, upstream)
                    assert await adapter.get_preview_url(session_id=handle, port=8000) is None
                second_url = await adapter.get_preview_url(session_id=second, port=3000)
                marker = "from http.server import BaseHTTPRequestHandler,HTTPServer\n" + (
                    "class H(BaseHTTPRequestHandler):\n def do_GET(self):\n  self.send_response(200);"
                    "self.end_headers();self.wfile.write(b'second preview')\n"
                    "HTTPServer(('127.0.0.1',3000),H).serve_forever()")
                rc, _, _ = await adapter._run(["docker", "exec", "-d", second, "python3", "-ISu", "-c", marker])
                assert rc == 0
                assert (await browser.get(second_url)).text == "second preview"
                started = await client.post(f"/api/sandbox/{active[0]}/start")
                assert started.status_code == 200 and started.json()["status"] == "running", started.text
                url = started.json()["previewUrl"]
                assert urlsplit(url).hostname in {"localhost", "127.0.0.1"}
                assert (await browser.get(url + "/api/health")).status_code == 200
                trigger = {"workflow_id": "ResearchWorkflow", "trigger_source": "page"}
                assert (await browser.post(url + "/api/workflows/trigger", json=trigger)).status_code == 401
                auth = {"Authorization": "Bearer " + app_token}
                browser_binary = os.environ.get("MOZAIKS_QUALIFICATION_PLAYWRIGHT_PYTHON")
                if browser_binary and allow_fourth:
                    # A separate reachable loopback server records physical connections,
                    # including attempts that a browser's CORS policy might conceal.
                    rejected = []
                    async def unexpected(reader, writer):
                        rejected.append(1)
                        writer.close()

                    recipient = await asyncio.start_server(unexpected, "127.0.0.1", 0)
                    try:
                        driver = Path(__file__).parent / "helpers/journey_preview_chromium.py"
                        proc = await asyncio.create_subprocess_exec(browser_binary, "-B", str(driver),
                            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                        packet = {"url": url, "token": app_token, "issuer": registry.issuer,
                                  "proxy": f"socks5://127.0.0.1:{browser.proxies[urlsplit(url).netloc]}",
                                  "denied_origin": f"http://127.0.0.1:{recipient.sockets[0].getsockname()[1]}"}
                        try:
                            stdout, stderr = await asyncio.wait_for(proc.communicate(json.dumps(packet).encode()), 125)
                        finally:
                            if proc.returncode is None:
                                proc.kill()
                                await proc.wait()
                        assert proc.returncode == 0, stderr.decode(errors="replace")[-1600:]
                        report = json.loads(stdout)
                        assert report["terminal"] == "chat.run_complete" and not rejected
                        report["disallowed_recipient_connections"] = len(rejected)
                        (tmp_path / "browser.json").write_text(json.dumps(report), "utf8")
                        events = [{"type": report["terminal"]}]
                    finally:
                        recipient.close()
                        await recipient.wait_closed()
                else:
                    result = await browser.post(url + "/api/workflows/trigger", json=trigger, headers=auth)
                    assert result.status_code == 200, (result.text, len(jwks_reads))
                    assert jwks_reads
                    ws_url = "ws://" + urlsplit(url).netloc + result.json()["websocket_url"]
                    protocol_token = base64.urlsafe_b64encode(app_token.encode()).decode().rstrip("=")
                    events = []
                    async with (asyncio.timeout(50), websockets.connect(ws_url, subprotocols=["mozaiks.bearer.v1", protocol_token],
                                                                       proxy=None, sock=await asyncio.to_thread(_managed_socket, browser.proxies[urlsplit(url).netloc], ws_url)) as ws):
                        async for message in ws:
                            frame = json.loads(message)
                            events.append(frame)
                            if frame.get("type") in {"chat.run_complete", "chat.error"}:
                                break
                    assert events[-1].get("type") == "chat.run_complete", [f.get("type") for f in events]
                assert jwks_reads
                assert len(received) == 2 and received[1]["text"]["format"]["type"] == "json_schema"
                assert received[1]["text"]["format"]["strict"] is True
                edit = await luna.factory_agent(monkeypatch, "refinement")
                assert (await edit.ask("edit")).body == "ok"
                with pytest.raises(RateLimitError) as error:
                    await edit.ask("one further edit")
                assert len(received) == expected_sends and len(arrivals) > len(received)
                assert all(x["model"] == "gpt-6-luna" for x in received)
                assert arrivals and all(pin == gate.instance for pin in arrivals)
                committed = luna.rows(journal)[-1]["committed_nusd"]
                assert committed == (budget if allow_fourth else 3 * luna.SETTLED)
                if not allow_fourth:
                    assert committed < budget and committed + luna.RESERVE == budget + 1

                compare = """import http.client,json,os,sys
from urllib.parse import urlsplit
u=urlsplit(os.environ['MOZAIKS_JOURNEY_GATEWAY_BASE_URL'])
payload=json.load(sys.stdin);c=http.client.HTTPConnection(u.hostname,u.port,timeout=4)
c.request('POST',payload['path'],json.dumps(payload['body']),{'Content-Type':'application/json','Authorization':'Bearer '+payload['token'],'X-Mozaiks-Journey-Instance':os.environ['MOZAIKS_JOURNEY_ALLOWANCE_ID']})
r=c.getresponse();print(r.status);c.close()"""
                async def request(handle, token, path):
                    data = json.dumps({"token": token, "path": path, "body": luna.request_body()}).encode()
                    return await _inside(adapter, handle, compare, payload=data)
                assert await request(second, a["key"], "/v1/responses") == "401"
                assert await request(second, b["key"], "/v1/chat/completions") == "404"
                assert await request(second, b["key"], "/v1/responses") == "429"
                # Every other participant runs in a different network namespace.
                for endpoint in (upstream, url):
                    address, port = urlsplit(endpoint).hostname, urlsplit(endpoint).port
                    denied = await _inside(adapter, second, "import socket,sys,json\na,p=json.load(sys.stdin)\n"
                        "s=socket.socket();s.settimeout(1);print(s.connect_ex((a,p))!=0);s.close()",
                        payload=json.dumps([address,port]).encode())
                    assert denied == "True"
                # Losing Studio's model task must never release a registered OIDC origin.
                channel = adapter._journeys.channels[first]
                channel.model.cancel()
                await asyncio.gather(channel.model, return_exceptions=True)
                registry.remove.side_effect = preview_sessions.KeycloakPreviewRegistrationError("fixture issuer unavailable")
                assert (await client.post(f"/api/sandbox/{active[0]}/stop")).status_code == 503
                assert await adapter._journeys._command("port", first + "-origin", "3000") == urlsplit(url).netloc
                held = await manager._store.get(active[0])
                assert held["keycloak_issuer"] == registry.issuer
                app_ttl = await adapter._journeys._command("inspect", "--format", "{{index .Config.Cmd 0}}", first)
                holder_ttl = await adapter._journeys._command("inspect", "--format", "{{index .Config.Cmd 0}}", first + "-origin")
                assert 0 < int(app_ttl) <= 86400 and holder_ttl == "infinity"
                await adapter._journeys._command("stop", "-t", "1", first)
                # Simulate a restarted manager well beyond the original app/cleanup TTL.
                # The unavailable issuer still owns the exact callback. Touch only this
                # preview during recovery so the independent second preview keeps its clock.
                from datetime import timedelta
                recovered = ArtifactPreviewSessionManager(provider_resolver=lambda: ("docker", adapter), store=manager._store)
                with monkeypatch.context() as clock:
                    clock.setattr(preview_sessions, "_utcnow", lambda: held["expires_at"] + timedelta(days=7))
                    with pytest.raises(preview_sessions.KeycloakPreviewRegistrationError):
                        await recovered.stop(active[0])
                assert await adapter._journeys._command("port", first + "-origin", "3000") == urlsplit(url).netloc
                registry.remove.side_effect = None
                stopped = await client.post(f"/api/sandbox/{active[0]}/stop")
                assert stopped.status_code == 200, stopped.text
                active.pop(0)
                assert not await adapter._journeys._command("ps", "-aq", "--filter", "label=mozaiks.journey.preview=" + first)
                with pytest.raises(OSError):
                    await browser.get(url)
                assert (await browser.get(second_url)).text == "second preview"
                assert await request(second, a["key"], "/v1/responses") == "401"
                assert len(received) == expected_sends
                (tmp_path / "proof.json").write_text(json.dumps({
                    "physical_responses_posts": len(received), "gateway_responses_posts": len(arrivals),
                    "pinned_responses_posts": sum(value == gate.instance for value in arrivals),
                    "workflow_terminal": events[-1]["type"], "strict_schema": received[1]["text"]["format"]["strict"],
                    "retry_exception": type(error.value).__module__ + "." + type(error.value).__name__,
                    "fake_provider_statuses": [200, 200, 200] + ([503] if allow_fourth else []), "cap_nusd": budget, "journal_nusd": luna.rows(journal)[-1]["committed_nusd"],
                    "jwks_reads": len(jwks_reads), "network_mode": "none", "mounts": 0, "docker_port_bindings": 0,
                }, indent=2), "utf-8")
        finally:
            for sid in active:
                await manager.stop(sid)
                handle = route.allocation_handle(sid)
                assert await adapter.get_preview_url(session_id=handle, port=3000) is None
                assert not await adapter._journeys._command("ps", "-aq", "--filter", "label=mozaiks.journey.preview=" + handle)
            await gate.client.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("only_loopback")
@pytest.mark.skipif(not os.getenv("MOZAIKS_QUALIFICATION_TEST_IMAGE"), reason="requires a pinned local preview image")
async def test_stopping_preview_with_queued_model_request_never_sends_it(monkeypatch, tmp_path):
    from mozaiksai.core.adapters.docker_sandbox import DockerSandboxAdapter
    from mozaiksai.core.sandbox.preview_sessions import ArtifactPreviewSessionManager
    from mozaiksai.core.sandbox.preview_store import MongoPreviewStore
    from mozaiksai.core.tokens.guard import TokenUsageGuard
    from tests.helpers.preview_mongo import FakePreviewDatabase

    image = os.environ["MOZAIKS_QUALIFICATION_TEST_IMAGE"]
    monkeypatch.setenv("SANDBOX_TEMPLATE", image)
    monkeypatch.setattr(TokenUsageGuard, "check_or_raise", AsyncMock())
    adapter = DockerSandboxAdapter(image=image)
    store = MongoPreviewStore(FakePreviewDatabase())
    manager = ArtifactPreviewSessionManager(provider_resolver=lambda: ("docker", adapter), store=store)
    journal = tmp_path / "queued.jsonl"
    app = luna.launch_cli(monkeypatch, journal, luna.RESERVE + 2 * luna.SETTLED)
    gate = app.routes[0].endpoint.__self__
    arrived, release = asyncio.Event(), asyncio.Event()
    receives = []
    upstream = FastAPI()

    @upstream.post("/v1/responses")
    async def provider():
        receives.append(1)
        arrived.set()
        await release.wait()
        return JSONResponse(luna.completed())

    sid = None
    tasks = []
    try:
        async with luna.loopback(app) as gateway, luna.loopback(upstream) as origin:
            luna.worker_environment(monkeypatch, gateway, gate.instance)
            monkeypatch.setattr(meter, "UPSTREAM_ORIGIN", origin)
            state = await manager.create_or_reuse("fixture", app_id="studio", user_id="owner",
                                                  target_app_id="queued-app", build_registry_id="build")
            sid = state.sandbox_id
            build = await luna.factory_agent(monkeypatch, "genesis")
            tasks.append(asyncio.create_task(build.ask("hold first build")))
            await asyncio.wait_for(arrived.wait(), 10)
            worker = """import json, os, sys, urllib.request
headers={'Content-Type':'application/json', 'Authorization':'Bearer '+os.environ['JOURNEY_GATEWAY_TOKEN'],
         'X-Mozaiks-Journey-Instance':os.environ['MOZAIKS_JOURNEY_ALLOWANCE_ID']}
url=os.environ['MOZAIKS_JOURNEY_GATEWAY_BASE_URL']+'/responses'
urllib.request.urlopen(urllib.request.Request(url,data=sys.stdin.buffer.read(),headers=headers), timeout=25).read()"""
            tasks.append(asyncio.create_task(adapter._run(["docker", "exec", "-i", route.allocation_handle(sid),
                               "python3", "-ISu", "-c", worker], input_data=json.dumps(luna.request_body()).encode(), timeout=35)))
            async with asyncio.timeout(12):
                while gate.pending != 2:
                    await asyncio.sleep(0.03)
            await manager.stop(sid)
            release.set()
            async with asyncio.timeout(15):
                while gate.pending:
                    await asyncio.sleep(0.03)
            assert (await tasks[0]).body == "ok"
            assert receives == [1] and [r["phase"] for r in luna.rows(journal)] == ["attempt", "result"]
            assert gate.committed_nusd == luna.SETTLED and await store.get(sid) is None
    finally:
        release.set()
        if sid:
            await manager.stop(sid)
        await asyncio.gather(*tasks, return_exceptions=True)
        await gate.client.aclose()
