"""Local-only dependencies for the synthetic lending preview. No real provider transport."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import socket
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import uvicorn

from mozaiksai.core.runtime.app.paths import app_bundle_workspace_path
from mozaiksai.core.sandbox import journey_preview
from mozaiksai.core.sandbox.preview_sessions import ArtifactPreviewSessionManager
from mozaiksai.core.sandbox.preview_store import MongoPreviewStore
from scripts import journey_provider_meter as meter
from scripts.reference_lending.browser import Login, run_browser
from scripts.reference_lending.fixture import APP_ID
from scripts.reference_lending.journal import PinnedJournal

LOOPBACK = "127.0.0.1"
REGISTRAR = "lending-preview-registrar"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        return sock.getsockname()[1]


def _realm(realm: str, accounts: list[Login], secret: str) -> dict:
    """Import into a new disposable test realm only. Roles come from server-managed groups."""
    mapper = {
        "name": "test membership", "protocol": "openid-connect",
        "protocolMapper": "oidc-group-membership-mapper",
        "config": {"claim.name": "roles", "full.path": "false", "access.token.claim": "true",
                   "id.token.claim": "false", "userinfo.token.claim": "false"},
    }
    reference = Path(__file__).resolve().parents[2] / "examples/canonical-apps/community/tests/identity-realm.json"
    scopes = [row for row in json.loads(reference.read_text("utf-8"))["clientScopes"]
              if row["name"] in {"basic", "email", "profile"}]
    basic, = [row for row in scopes if row["name"] == "basic"]
    basic["protocolMappers"].append(mapper)
    # Explicit scope imports replace Keycloak defaults. Its Admin REST API needs
    # both this scope and its realm-specific audience on the registrar alone.
    scopes.append({
        "name": "kc-admin-api", "protocol": "openid-connect",
        "attributes": {"include.in.token.scope": "true"},
        "protocolMappers": [{"name": "Admin API Audience", "protocol": "openid-connect",
                             "protocolMapper": "oidc-admin-api-audience-mapper",
                             "config": {"access.token.claim": "true", "id.token.claim": "false"}}],
    })
    return {
        "realm": realm, "enabled": True, "sslRequired": "none", "registrationAllowed": False,
        # Disposable realm only. Permit just the two mapper types installed
        # by KeycloakPreviewRegistrar. Do not grant manage-realm.
        "attributes": {"allowedProtocolMapperTypesForClientAdministrators":
                       "oidc-audience-mapper,oidc-hardcoded-claim-mapper"},
        "clientScopeMappings": {"realm-management": [{"client": REGISTRAR, "roles": ["manage-clients"]}]},
        "groups": [{"name": user.username} for user in accounts],
        "clientScopes": scopes,
        "defaultDefaultClientScopes": ["basic", "email", "profile"], "defaultOptionalClientScopes": [],
        "clients": [{"clientId": REGISTRAR, "secret": secret, "serviceAccountsEnabled": True,
                     "publicClient": False, "standardFlowEnabled": False, "directAccessGrantsEnabled": False,
                     "fullScopeAllowed": False, "defaultClientScopes": ["basic", "kc-admin-api"], "optionalClientScopes": [],
                     "protocolMappers": [{"name": "registrar permissions", "protocol": "openid-connect",
                                          "protocolMapper": "oidc-usermodel-client-role-mapper",
                                          "config": {"usermodel.clientRoleMapping.clientId": "realm-management",
                                                     "claim.name": "resource_access.realm-management.roles",
                                                     "jsonType.label": "String", "multivalued": "true",
                                                     "access.token.claim": "true"}}]}],
        "users": [
            {"username": "service-account-" + REGISTRAR, "serviceAccountClientId": REGISTRAR,
             "enabled": True, "clientRoles": {"realm-management": ["manage-clients"]}},
            *[{"username": user.username, "enabled": True, "firstName": "Synthetic", "lastName": user.username,
               "email": user.username + "@example.invalid", "emailVerified": True,
               "groups": ["/" + user.username],
               "credentials": [{"type": "password", "value": user.password, "temporary": False}]}
              for user in accounts],
        ],
    }


async def start_identity(owner, distribution: Path, root: Path):
    if (distribution / "data").exists() or not (distribution / "bin/kc.sh").is_file():
        raise ValueError("Use a pristine Keycloak distribution")
    kc = shutil.copytree(distribution, root / "kc")
    realm = "lending-" + uuid4().hex
    accounts = [Login(role, secrets.token_urlsafe(24)) for role in ("member", "coordinator")]
    secret = secrets.token_urlsafe(32)
    folder = kc / "data/import"
    folder.mkdir(mode=0o700, parents=True)
    config = folder / (realm + "-realm.json")
    config.write_text(json.dumps(_realm(realm, accounts, secret)), encoding="utf-8")
    port = _free_port()
    server = f"http://{LOOPBACK}:{port}"
    issuer = server + "/realms/" + realm
    owner.start("keycloak", [str(kc / "bin/kc.sh"), "start-dev", "--import-realm", "--http-host", LOOPBACK,
                             "--http-port", str(port), "--cache=local", "--hostname", server],
                env={"PATH": os.environ["PATH"], "HOME": str(root),
                     "JAVA_OPTS_KC_HEAP": "-Xms128m -Xmx512m"}, service=True)
    async with asyncio.timeout(150), httpx.AsyncClient(trust_env=False, timeout=2) as client:
        while True:
            owner.check()
            try:
                response = await client.get(issuer + "/.well-known/openid-configuration")
                if response.status_code == 200 and response.json()["issuer"] == issuer:
                    break
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.5)
    config.unlink()
    os.environ.update(ENV="test", AUTH_ENABLED="true", AUTH_PROVIDER="keycloak", KEYCLOAK_URL=server,
                      KEYCLOAK_REALM=realm, KEYCLOAK_CLIENT_ID="studio-api",
                      MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_ID=REGISTRAR,
                      MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_SECRET=secret)
    return issuer, accounts


async def verify_registrar(owner, distribution: Path, root: Path) -> None:
    """Check the real registrar with a reserved loopback callback. No user session."""
    from mozaiksai.core.sandbox.keycloak_registration import resolve_keycloak_preview_registrar

    saved = os.environ.copy()
    os.environ.clear()
    try:
        os.environ.update(PATH=saved["PATH"], HOME=str(root), ENV="test")
        issuer, _ = await start_identity(owner, distribution, root)
        registrar = resolve_keycloak_preview_registrar()
        if registrar is None or registrar.issuer != issuer:
            raise RuntimeError("Unowned registrar")
        sid = uuid4().hex
        with socket.socket() as callback:
            callback.bind((LOOPBACK, 0))
            try:
                result = await registrar.register(
                    sandbox_id=sid, target_app_id=APP_ID,
                    preview_url=f"http://{LOOPBACK}:{callback.getsockname()[1]}", callback_path="/auth/callback",
                )
                if (result.get("AUTH_ISSUER") != issuer or result.get("AUTH_AUDIENCE") != "mozaiks-preview-api-" + sid
                        or result.get("VITE_OIDC_CLIENT_ID") != "mozaiks-preview-" + sid
                        or result.get("VITE_OIDC_SCOPE") != "openid profile email"):
                    raise RuntimeError("Unexpected registrar contract")
            finally:
                # Stock registrar checks exact ownership and absence after deletion.
                await registrar.remove(sandbox_id=sid)
        owner.check()
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _zero_gateway(path: Path):
    rates, digest = meter.pricing_rates(meter.LUNA_PRICING, "gpt-6-luna")
    limits = meter.Limits("gpt-6-luna", 1, 16, 0, rates["input_per_1m_usd"], rates["cached_input_per_1m_usd"],
                          rates["output_per_1m_usd"], meter.StandardTextCeiling.from_pricing(rates), "responses")
    meter.authorize_responses(path, limits, digest)

    def deny(request):
        raise RuntimeError("No upstream in fixture rehearsal")

    return meter.ProviderGateway(limits=limits, token=secrets.token_hex(32), upstream_key="unusable-fixture",
                                 client=httpx.AsyncClient(transport=httpx.MockTransport(deny), trust_env=False),
                                 journal=path, pricing_sha256=digest, lease_expiry_utc=int(time.time()) + 3600)


@asynccontextmanager
async def zero_gateway(directory: Path):
    directory = directory.absolute()
    with ExitStack() as stack:
        pinned = PinnedJournal(stack, directory)
        gateway = _zero_gateway(directory / "fixture.jsonl")
        async with gateway.client:
            approved = {**meter._allowance(gateway.journal, gateway.limits, gateway.pricing_sha256),
                        "grant_id": gateway.instance}
            pinned.capture(meter._allowance_path(gateway.journal), json.dumps(approved).encode())
            pinned.capture(meter._claim_path(gateway.journal), b"claimed\n")
            pinned.capture(gateway.journal, b"")
            async with _serve_zero(gateway):
                yield
            pinned.verify()


@asynccontextmanager
async def _serve_zero(gateway):
    attempted = 0
    app = meter.make_app(gateway)

    @app.middleware("http")
    async def count(request, call_next):
        nonlocal attempted
        if request.method == "POST":
            attempted += 1
        return await call_next(request)

    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False, lifespan="off"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        raise RuntimeError("Unable to open local zero-spend meter")
                    await asyncio.sleep(0.01)
            os.environ.update(
                LLM_PRIMARY_API_TYPE="openai", LLM_PRIMARY_MODEL="gpt-6-luna", LLM_PRIMARY_API_KEY=gateway.token,
                OPENAI_API_KEY=gateway.token, LLM_USE_RESPONSES_API="true", LLM_REASONING_EFFORT="medium",
                LLM_MAX_TOKENS=str(gateway.limits.output_tokens), JOURNEY_GATEWAY_TOKEN=gateway.token,
                MOZAIKS_JOURNEY_ALLOWANCE_ID=gateway.instance,
                MOZAIKS_JOURNEY_GATEWAY_BASE_URL=f"http://{LOOPBACK}:{sock.getsockname()[1]}/v1",
            )
            if await journey_preview.gateway_instance() != gateway.instance:
                raise RuntimeError("Meter handshake failed")
            yield
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)
            if attempted or gateway.attempts or gateway.journal.stat().st_size:
                raise RuntimeError("Fixture attempted inference")


async def exercise(manager, adapter, identity, files, issuer, accounts, directory):
    with (directory / "owner.json").open("x") as receipt:
        json.dump(identity, receipt)
        receipt.flush()
        os.fsync(receipt.fileno())
    state = await manager.create(**identity)
    sid = state.sandbox_id
    try:
        with (directory / "allocation.json").open("x") as receipt:
            json.dump({"sandbox_id": sid, "issuer": issuer, **identity}, receipt)
            receipt.flush()
            os.fsync(receipt.fileno())
        await manager.sync(sid, [{"path": k, "content": v} for k, v in files.items()], [])
        handle = journey_preview.allocation_handle(sid)

        async def verify():
            current = await manager.require_owner(sid, app_id=identity["app_id"], user_id=identity["user_id"])
            if (any(getattr(current, name) != value for name, value in identity.items())
                    or current.session_id != handle or current.provider != "docker" or set(current.paths) != set(files)):
                raise RuntimeError("Preview binding changed")
            for name, text in files.items():
                data = await adapter.read_file(session_id=handle, path="/workspace/" + app_bundle_workspace_path(name))
                if data != text:
                    raise RuntimeError("Served source changed")

        await verify()
        ready = await manager.start(sid)
        if ready.status != "running" or ready.keycloak_issuer != issuer:
            raise RuntimeError("Preview failed to start against owned issuer")
        result = await run_browser(sid, issuer, *accounts, directory / "browser")
        await verify()
        if result.get("sandbox_sha256") != hashlib.sha256(sid.encode()).hexdigest():
            raise RuntimeError("Wrong browser receipt")
        return result
    finally:
        await manager.stop(sid)


@contextmanager
def recovery_directory(output: Path):
    # Preserve the local session store on every error, including a lost create acknowledgement.
    recovery = output.resolve() / "recovery"
    recovery.mkdir(mode=0o700, exist_ok=False)
    yield recovery
    if recovery.is_symlink() or not recovery.is_dir():
        raise RuntimeError("Recovery ownership changed")
    shutil.rmtree(recovery)


async def preview(owner, args, evidence, files):
    from motor.motor_asyncio import AsyncIOMotorClient

    from mozaiksai.core.adapters.docker_sandbox import DockerSandboxAdapter

    # This CLI is a dedicated process. Never import operator credentials or an existing Mongo database.
    saved = os.environ.copy()
    with recovery_directory(args.output) as root:
        os.environ.clear()
        os.environ.update(PATH=saved["PATH"], HOME=str(root), ENV="test", MOZAIKS_PREVIEW_PROVIDER="docker")
        if "PLAYWRIGHT_BROWSERS_PATH" in saved:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = saved["PLAYWRIGHT_BROWSERS_PATH"]
        try:
            db = root / "db"
            db.mkdir()
            port = _free_port()
            owner.start("mongo", [str(args.mongod.resolve()), "--dbpath", str(db), "--bind_ip", LOOPBACK,
                                  "--port", str(port), "--wiredTigerCacheSizeGB", "0.25"],
                        service=True, env={"PATH": saved["PATH"], "HOME": str(root)})
            client = AsyncIOMotorClient(LOOPBACK, port, serverSelectionTimeoutMS=10000)
            try:
                if (await client.admin.command("getCmdLineOpts"))["parsed"]["storage"]["dbPath"] != str(db):
                    raise RuntimeError("Unowned preview metadata store")
                issuer, accounts = await start_identity(owner, args.keycloak, root)
                adapter = DockerSandboxAdapter(image=evidence["image_id"])
                store = MongoPreviewStore(db=client["fixture"])
                manager = ArtifactPreviewSessionManager(
                    provider_resolver=lambda: ("docker", adapter), store=store,
                )
                identity = {"artifact_id": evidence["fixture_version"], "app_id": "fixture-studio",
                            "user_id": "fixture-owner", "target_app_id": APP_ID,
                            "build_registry_id": "fixture-" + evidence["run_id"]}
                async with zero_gateway(args.output), asyncio.timeout(1000):
                    result = await exercise(manager, adapter, identity, files, issuer, accounts, args.output)
                    if await store.list():
                        raise RuntimeError("Preview cleanup is incomplete")
                    owner.check()
                evidence.update(browser=result, model_calls=0, preview=identity)
            finally:
                client.close()
        finally:
            os.environ.clear()
            os.environ.update(saved)
            if not owner.close():
                raise RuntimeError("Service cleanup unverified")
