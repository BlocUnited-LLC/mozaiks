"""Fixture-only orchestration for the Ubuntu Reading Plan callback trial."""
import asyncio
from contextlib import asynccontextmanager, nullcontext
import ipaddress
import json
import os
import shlex
import sys
from pathlib import Path

def mark(phase):
    if __name__ == "__main__":
        print(f"reading_plan_callback_stage={phase}", flush=True)


mark("entry_imports")
import launch_callback
from isolated_preview import IsolatedPreviewAdapter

from issuer_relay import ISSUER, host_forward, loopback


def private_write(root, name, payload):
    path = root / name
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
        json.dump(payload, stream)


async def allocate_and_launch(root, *, receipt, inventory, actor, manager, resolve_files, launch, store, prepare=lambda state: nullcontext()):
    if actor["subject"] != receipt["ownerSubject"] or not actor["username"].startswith("fixture-"):
        raise ValueError("synthetic actor does not own the registered draft")
    mark("artifact_resolve")
    app, files = await resolve_files()
    if app != receipt["appId"]:
        raise ValueError("resolved artifact belongs to another app")
    mark("preview_allocate")
    state = await manager.create_or_reuse(receipt["artifactId"], app_id="mozaiks-factory",
        user_id=receipt["ownerSubject"], target_app_id=app, build_registry_id=receipt["buildRegistryId"])
    handoffs = []
    cleanup_attempted = False
    try:
        mark("preview_sync")
        await manager.sync(state.sandbox_id, [{"path": path, "content": body} for path, body in files.items()], [])
        async with prepare(state):
            try:
                mark("preview_start")
                started = await manager.start(state.sandbox_id)
                if started.status != "running" or started.preview_url != "http://127.0.0.1:3000":
                    raise RuntimeError("isolated preview failed to start")
                private_write(root, "reading-callback-job.json",
                              {key: inventory[key] for key in ("job", "networkId", "identityId", "browserImage")})
                handoffs.append("reading-callback-job.json")
                private_write(root, "reading-callback-actor.json",
                              {key: actor[key] for key in ("username", "password", "subject")})
                handoffs.append("reading-callback-actor.json")
                mark("launch_handoff")
                await launch(root)
            finally:
                if await store.get(state.sandbox_id) is not None:
                    cleanup_attempted = True
                    await manager.stop(state.sandbox_id)
    finally:
        try:
            if not cleanup_attempted and await store.get(state.sandbox_id) is not None:
                await manager.stop(state.sandbox_id)
        finally:
            for name in handoffs:
                (root / name).unlink(missing_ok=True)


def check_registrar(registrar):
    if registrar is None or registrar.issuer != ISSUER:
        raise ValueError("managed_registrar_issuer_must_match_browser_fixture")


async def main(root):
    mark("product_imports")
    from mozaiksai.core.auth.dependencies import UserPrincipal
    from mozaiksai.core.sandbox.keycloak_registration import resolve_keycloak_preview_registrar
    from mozaiksai.core.sandbox.preview_sessions import ArtifactPreviewSessionManager, MongoPreviewStore
    from mozaiksai.hosts import studio

    mark("registrar_config")
    check_registrar(resolve_keycloak_preview_registrar())
    mark("handoff")
    receipt = launch_callback.private_json(root, "reading-list-workbench.json")
    inventory = launch_callback.private_json(root, "reading-owned-inventory.json")
    actor = launch_callback.private_json(root, "reading-synthetic-owner.json")
    adapter = IsolatedPreviewAdapter(network_id=inventory["networkId"], job=inventory["job"],
        image=inventory["previewImage"], peer_ids={"identity": inventory["identityId"], "db": inventory["dbId"]})
    profile = {
        "MOZAIKS_LLM_CONFIG_SKIP_MONGO": "1", "LLM_PRIMARY_API_TYPE": "openai",
        "LLM_PRIMARY_MODEL": "gpt-6-luna", "LLM_PRIMARY_API_KEY": "reading-approval-synthetic",
        "LLM_PRIMARY_BASE_URL": "http://127.0.0.1:18763/v1", "LLM_USE_RESPONSES_API": "false",
        "LLM_FALLBACK_ENABLED": "false",
    }
    os.environ.update({"MOZAIKS_PREVIEW_ENV_" + key: value for key, value in profile.items()})
    store = MongoPreviewStore()
    manager = ArtifactPreviewSessionManager(provider_resolver=lambda: ("docker", adapter), store=store)
    principal = UserPrincipal(user_id=receipt["ownerSubject"], app_id="mozaiks-factory",
        provider="fixture", roles=[], scopes=["access_as_user"], raw_claims={}, email=None, name="Fixture Owner")

    async def resolve_files():
        return await studio._resolve_preview_artifact(principal, receipt["artifactId"], receipt["buildRegistryId"])

    @asynccontextmanager
    async def prepare(state):
        import httpx

        docker = launch_callback.docker
        mark("identity_inspect")
        peer, = json.loads(docker(["container", "inspect", inventory["identityId"]], timeout=10).stdout)
        endpoint = peer["NetworkSettings"]["Networks"][inventory["job"]]
        if (peer["Id"] != inventory["identityId"]
                or peer["Config"]["Labels"].get("org.mozaiks.test-boundary") != inventory["job"]
                or endpoint["NetworkID"] != inventory["networkId"]):
            raise ValueError("fixture identity is outside its owned network")
        address = str(ipaddress.IPv4Address(endpoint["IPAddress"]))
        mark("issuer_stage")
        source = Path(__file__).with_name("issuer_relay.py").read_text(encoding="utf-8")
        docker(["exec", "-i", state.session_id, "python", "-IB", "-c",
                "from pathlib import Path; import sys; Path('/tmp/issuer_relay.py').write_text(sys.stdin.read())"],
               input=source, timeout=10)
        mark("issuer_start")
        result = await adapter.run_command(session_id=state.session_id,
            command=f"python -IB /tmp/issuer_relay.py preview {address}", background=True, timeout_seconds=8)
        if not result.success:
            raise RuntimeError("preview loopback issuer failed to start")
        discovery = ISSUER + "/.well-known/openid-configuration"
        with loopback(host_forward(docker, preview_id=state.session_id, address=address), registrar=True):
            mark("issuer_host_discovery")
            async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=8) as client:
                response = await client.get(discovery)
                if response.status_code != 200 or response.json().get("issuer") != ISSUER:
                    raise RuntimeError("registrar discovery issuer mismatch")
            mark("issuer_preview_discovery")
            exact = ("import json, urllib.request; "
                     f"assert json.load(urllib.request.urlopen('{discovery}', timeout=3))['issuer']=='{ISSUER}'")
            ready = await adapter.run_command(session_id=state.session_id,
                command="python -IB -c " + shlex.quote(exact), timeout_seconds=8)
            if not ready.success:
                raise RuntimeError("preview discovery issuer mismatch")
            mark("model_stage")
            model_source = Path(__file__).with_name("scripted_model.py").read_text(encoding="utf-8")
            docker(["exec", "-i", state.session_id, "python", "-IB", "-c",
                    "from pathlib import Path; import sys; Path('/tmp/scripted_model.py').write_text(sys.stdin.read())"],
                   input=model_source, timeout=10)
            model_command = "python -IB /tmp/scripted_model.py"
            if receipt.get("fixtureVersion") == "reader-v2":
                v2_root = Path(__file__).parent.with_name("reading-plan-approval-v2")
                for name in ("fixture_v2.py", "scripted_model_v2.py"):
                    docker(["exec", "-i", state.session_id, "python", "-IB", "-c",
                            "from pathlib import Path; import sys; Path('/tmp', sys.argv[1]).write_text(sys.stdin.read())",
                            name], input=(v2_root / name).read_text(encoding="utf-8-sig"), timeout=10)
                # -I omits the script directory, so add only this fixture staging directory.
                model_command = "python -IB -c " + shlex.quote(
                    "import runpy,sys;sys.path.insert(0,'/tmp');"
                    "runpy.run_path('/tmp/scripted_model_v2.py',run_name='__main__')"
                )
            positive = root / "reading-v2-positive.json"
            if positive.exists():
                if (receipt.get("fixtureVersion") != "reader-v2"
                        or launch_callback.private_json(root, positive.name) != {"positiveOnly": True}):
                    raise ValueError("invalid positive-only fixture selection")
                model_command += " --positive-only"
            mark("model_start")
            model = await adapter.run_command(session_id=state.session_id,
                command=model_command, background=True, timeout_seconds=8)
            if not model.success:
                raise RuntimeError("scripted loopback model failed to start")
            mark("model_readiness")
            health = ("import urllib.request; assert urllib.request.urlopen("
                      "'http://127.0.0.1:18763/ready', timeout=3).status == 204")
            model_ready = await adapter.run_command(session_id=state.session_id,
                command="python -IB -c " + shlex.quote(health), timeout_seconds=8)
            if not model_ready.success:
                raise RuntimeError("scripted loopback model failed readiness")
            yield

    await allocate_and_launch(root, receipt=receipt, inventory=inventory, actor=actor,
                              manager=manager, resolve_files=resolve_files, launch=launch_callback.main,
                              store=store, prepare=prepare)


if __name__ == "__main__":
    try:
        mark("job_config")
        launch_callback.require_public_job(os.environ, sys.platform)
        scratch = Path(sys.argv[1]).resolve(strict=True)
        if not scratch.is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)):
            raise ValueError("fixture root must be runner-owned scratch")
        asyncio.run(main(scratch))
    except Exception as error:
        print(f"reading_plan_fixture_boot=failed category={type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
