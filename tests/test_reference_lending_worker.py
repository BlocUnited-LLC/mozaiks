"""Provider-free checks for the single synthetic preview entrypoint."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts.reference_lending import rehearsal, worker


def test_fixture_is_replayable_and_refuses_drift():
    raw = worker.saved_fixture()
    assert raw == worker.saved_fixture()
    files = worker.read_saved(raw, worker.sha(raw))
    assert json.loads(files["app.json"])["appId"] == worker.APP_ID
    assert worker.sha((worker.ROOT / worker.SCENARIO).read_bytes()) == worker.EXPECTED_SCENARIO
    with pytest.raises(ValueError, match="Unexpected fixture"):
        worker.read_saved(raw + b" ", worker.sha(raw + b" "))


def test_recovery_retained_on_uncertain_exit(tmp_path):
    with pytest.raises(KeyboardInterrupt), rehearsal.recovery_directory(tmp_path) as root:
        (root / "lease").touch()
        raise KeyboardInterrupt()
    assert (root / "lease").is_file()
    success = tmp_path / "success"
    success.mkdir()
    with rehearsal.recovery_directory(success) as owned:
        (owned / "lease").touch()
    assert not owned.exists()
    assert (root / "lease").exists()


@pytest.mark.asyncio
async def test_no_provider_admission_or_second_claim(tmp_path):
    meter = rehearsal.meter
    journal = tmp_path / "fixture.jsonl"
    gate = rehearsal._zero_gateway(journal)
    async with gate.client, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=meter.make_app(gate)), base_url="http://127.0.0.1",
        headers={"Authorization": f"Bearer {gate.token}", "X-Mozaiks-Journey-Instance": gate.instance},
    ) as client:
        assert (await client.get("/_mozaiks/journey")).status_code == 200
        payload = {"model": "gpt-6-luna", "input": "test", "max_output_tokens": 16, "reasoning": {"effort": "medium"}}
        assert meter.journey_responses.accepts(payload, 16)
        response = await client.post("/v1/responses", json=payload)
        assert response.status_code == 429
    assert gate.attempts == 0 and journal.read_bytes() == b""
    with pytest.raises(ValueError, match="unused journal"):
        rehearsal._zero_gateway(journal)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["wrong_application", "changed_bytes", "browser", "revocation"])
async def test_missing_or_uncertain_preview_never_passes(monkeypatch, tmp_path, fault):
    sid = "0" * 32
    identity = dict(artifact_id="fixture-id", app_id="studio", user_id="owner",
                    target_app_id=worker.APP_ID, build_registry_id="fixture-build")
    files = {"app.json": "{}"}
    current = SimpleNamespace(**identity, provider="docker", session_id="mz-journey-" + sid, paths=list(files))
    if fault == "wrong_application":
        current.target_app_id = "other"
    manager = SimpleNamespace(create=AsyncMock(return_value=SimpleNamespace(sandbox_id=sid)), sync=AsyncMock(),
                              require_owner=AsyncMock(return_value=current), stop=AsyncMock(),
                              start=AsyncMock(return_value=SimpleNamespace(status="running", keycloak_issuer="local")))
    adapter = SimpleNamespace(read_file=AsyncMock(return_value="changed" if fault == "changed_bytes" else "{}"))
    browser = AsyncMock(return_value={"sandbox_sha256": worker.sha(sid.encode())})
    monkeypatch.setattr(rehearsal, "run_browser", browser)
    if fault == "browser":
        browser.side_effect = RuntimeError("browser")
    if fault == "revocation":
        manager.stop.side_effect = RuntimeError("revocation")
    with pytest.raises(RuntimeError):
        await rehearsal.exercise(manager, adapter, identity, files, "local", [], tmp_path)
    manager.stop.assert_awaited_once_with(sid)
    assert json.loads((tmp_path / "owner.json").read_text()) == identity
    if fault in {"wrong_application", "changed_bytes"}:
        browser.assert_not_awaited()


def test_disposable_realm_scopes_do_not_grant_admin_to_apps_or_users():
    from mozaiksai.core.sandbox.keycloak_registration import KeycloakPreviewRegistrar

    users = [rehearsal.Login(role, "fixture") for role in ("member", "coordinator")]
    realm = rehearsal._realm("local", users, "fixture")
    registrar, = realm["clients"]
    assert not registrar["publicClient"] and registrar["serviceAccountsEnabled"]
    assert not registrar["standardFlowEnabled"] and not registrar["directAccessGrantsEnabled"]
    assert registrar["defaultClientScopes"] == ["basic", "kc-admin-api"]
    assert registrar["optionalClientScopes"] == [] and registrar["fullScopeAllowed"] is False
    assert realm["clientScopeMappings"] == {
        "realm-management": [{"client": rehearsal.REGISTRAR, "roles": ["manage-clients"]}],
    }
    assert realm["defaultDefaultClientScopes"] == ["basic", "email", "profile"]
    assert realm["defaultOptionalClientScopes"] == []
    admin, = [s for s in realm["clientScopes"] if s["name"] == "kc-admin-api"]
    assert admin["attributes"] == {"include.in.token.scope": "true"}
    mapper, = admin["protocolMappers"]
    assert mapper["protocolMapper"] == "oidc-admin-api-audience-mapper"
    assert mapper["config"] == {"access.token.claim": "true", "id.token.claim": "false"}
    service, *people = realm["users"]
    assert service["clientRoles"] == {"realm-management": ["manage-clients"]}
    assert all(not {"clientRoles", "realmRoles", "serviceAccountClientId"}.intersection(p) for p in people)
    assert [p["groups"] for p in people] == [["/member"], ["/coordinator"]]
    client = KeycloakPreviewRegistrar(server_url="http://127.0.0.1:12345", realm="local",
                                      client_id=rehearsal.REGISTRAR, client_secret="fixture")
    desired = client._representation(sandbox_id="b" * 12 + "4bbb8" + "b" * 15, target_app_id=worker.APP_ID,
                                     origin="http://127.0.0.1:12346", callback="http://127.0.0.1:12346/auth/callback")
    assert desired["defaultClientScopes"] == ["basic", "profile", "email"]
    assert not desired["optionalClientScopes"] and not desired["fullScopeAllowed"]
    allowed = realm["attributes"]["allowedProtocolMapperTypesForClientAdministrators"].split(",")
    assert set(allowed) == {x["protocolMapper"] for x in desired["protocolMappers"]} == {
        "oidc-audience-mapper", "oidc-hardcoded-claim-mapper",
    }


@pytest.mark.parametrize("error", ["skip", "missing", "failure", "duplicate", "wrong-platform", None])
def test_host_proof_requires_the_real_docker_cases(tmp_path, error):
    from xml.etree.ElementTree import Element, ElementTree, SubElement

    root = Element("testsuite")

    def add(suite, name):
        return SubElement(root, "testcase", classname="tests.test_" + suite, name=name)

    for suite in worker.HOST_SUITES:
        add(suite, "test_example")
    win = add("isolated_journey_supervisor", "test_windows")
    SubElement(win, "skipped", message="Windows Job admission" if error != "wrong-platform" else "not installed")
    for case in ("outage", "insufficient-remaining"):
        add("journey_preview", f"test_studio_generated_workflow_and_edit_share_one_isolated_allowance[{case}]")
    if error != "missing":
        row = add("journey_preview", "test_stopping_preview_with_queued_model_request_never_sends_it")
        if error == "skip":
            SubElement(row, "skipped", message="requires a pinned local preview image")
        if error == "failure":
            SubElement(row, "failure")
        if error == "duplicate":
            add("journey_preview", "test_example")
    target = tmp_path / "report.xml"
    ElementTree(root).write(target)
    if error:
        with pytest.raises(ValueError):
            worker.check_report(target)
    else:
        assert worker.check_report(target) == {"passed": 8, "windows_only_skips": ["test_windows"]}


def test_host_child_gets_only_fixture_env(monkeypatch, tmp_path):
    from unittest.mock import Mock

    owner = Mock()
    owner.wait.return_value = 0
    monkeypatch.setenv("JOURNEY_UPSTREAM_OPENAI_API_KEY", "should-not-reach-tests")
    monkeypatch.setattr(worker, "check_report", lambda report: {"passed": 1})
    assert worker.host_checks(owner, tmp_path, "fake-image", tmp_path, tmp_path / "chrome") == {"passed": 1}
    env = owner.start.call_args.kwargs["env"]
    assert not any("KEY" in key or "TOKEN" in key or "SECRET" in key for key in env)
    assert env["MOZAIKS_QUALIFICATION_TEST_IMAGE"] == "fake-image"
    assert env["MOZAIKS_QUALIFICATION_PLAYWRIGHT_PYTHON"] == worker.sys.executable
    assert env["MOZAIKS_QUALIFICATION_CHROMIUM"] == str(tmp_path / "chrome")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 200])
async def test_exploratory_limits_stop_after_one_unsettled_fake_send(tmp_path, status):
    # The stock helper uses MockTransport, a synthetic key and a throwaway test journal.
    from tests import test_journey_luna_responses as luna

    max_nusd = 3_000_000_000
    ceiling = 1_050_000 * 550 + 128_000 * 825
    async with luna.exchange(tmp_path, httpx.Response(status, json={}),
                             budget=max_nusd, output_limit=128_000) as (client, received, journal):
        response = await client.post(luna.wire.PATH, json=luna.request_body())
        assert response.status_code == 502
        # A second queued caller must be refused locally, even with dollars left.
        assert (await client.post(luna.wire.PATH, json=luna.request_body())).status_code == 429
        assert len(received) == 1
        attempt, result = luna.rows(journal)
        assert attempt["budget_nusd"] == max_nusd and attempt["reserved_max_nusd"] == ceiling
        assert result["outcome"] == "unknown" and result["committed_nusd"] == ceiling
        assert result["status"] == status
        limits, digest = luna.limits(max_nusd, output_limit=128_000)
        with pytest.raises(FileExistsError):
            rehearsal.meter.ProviderGateway(limits=limits, token=luna.LOCAL, upstream_key=luna.UPSTREAM,
                                           client=client, journal=journal, pricing_sha256=digest)
