import copy

import pytest
from mozaiksai.core.sandbox.keycloak_registration import _callback

from browser_namespace import PREVIEW_ORIGIN, browser_command
from isolated_preview import GATEWAY, LABEL


def fixture():
    job = "reading-net-" + "c" * 32
    network = {"Id": "a" * 64, "Name": job, "Driver": "bridge", "Labels": {LABEL: job},
               "Internal": True, "EnableIPv6": False, "Options": {GATEWAY: "isolated"}}

    def peer(identity, address):
        return {"Id": identity * 64, "Config": {"Labels": {LABEL: job}}, "State": {"Running": True},
                "NetworkSettings": {"Networks": {job: {"NetworkID": network["Id"], "IPAddress": address}}},
                "Mounts": [], "HostConfig": {}}

    image = "sha256:" + "d" * 64
    return dict(job=job, network=network, preview=peer("b", "172.28.0.2"),
                identity=peer("e", "172.28.0.3"), image={"Id": image, "Config": {}}, browser_image=image)


def test_browser_joins_exact_preview_namespace_without_host_access():
    options = fixture()
    command = browser_command(**options)
    assert command[command.index("--network") + 1] == "container:" + options["preview"]["Id"]
    assert not set(command) & {"-p", "--publish", "-v", "--mount", "--privileged"}
    assert "--shm-size=512m" in command and "--memory=1g" in command
    assert "--read-only" in command and "--cap-drop=ALL" in command
    assert not any(arg.startswith("--ipc") for arg in command)
    assert f"READING_PREVIEW_ORIGIN={PREVIEW_ORIGIN}" in command
    assert ("READING_BROWSER_RESOLVER=MAP identity 172.28.0.3, EXCLUDE localhost, "
            "EXCLUDE 127.0.0.1, MAP * ~NOTFOUND") in command
    assert _callback(PREVIEW_ORIGIN, "/auth/callback") == (
        PREVIEW_ORIGIN, PREVIEW_ORIGIN + "/auth/callback")


@pytest.mark.parametrize("change", ["ipv6", "foreign_identity", "mount", "published", "image"])
def test_untrusted_browser_namespace_refuses(change):
    options = copy.deepcopy(fixture())
    if change == "ipv6":
        options["network"]["EnableIPv6"] = True
    elif change == "foreign_identity":
        options["identity"]["Config"]["Labels"] = {}
    elif change == "mount":
        options["preview"]["Mounts"] = [{"Destination": "/var/run/docker.sock"}]
    elif change == "published":
        options["preview"]["HostConfig"]["PortBindings"] = {"3000/tcp": [{}]}
    else:
        options["browser_image"] = "unreviewed"
    with pytest.raises(ValueError):
        browser_command(**options)

def test_callback_handoff_only_contains_disposable_identity_and_registered_draft():
    import json
    from callback_supervisor import callback_input

    receipt = {"appId": "app", "artifactId": "draft", "buildRegistryId": "build", "version": 1,
               "archiveSha256": "f" * 64, "ownerSubject": "owner", "privateExtra": "drop"}
    draft = {**receipt}
    actor = {"username": "fixture-owner", "password": "synthetic", "subject": "owner",
             "access_token": "drop"}
    issuer = "http://127.0.0.1:18182/realms/native-fixture"
    payload = json.loads(callback_input(receipt=receipt, active_preview=draft, actor=actor, issuer=issuer))
    assert "drop" not in str(payload)
    assert payload["receipt"]["artifactId"] == "draft"
    assert payload["actor"] == {"username": "fixture-owner", "password": "synthetic", "subject": "owner"}
    with pytest.raises(ValueError, match="differs"):
        callback_input(receipt=receipt, active_preview={**draft, "version": 2}, actor=actor, issuer=issuer)

@pytest.mark.parametrize("fail_stage", ["create", "attach"])
def test_browser_primary_error_survives_cleanup_and_only_emits_fixed_receipts(fail_stage, capsys):
    import json
    import subprocess
    from types import SimpleNamespace

    from callback_supervisor import run_callback

    inputs = fixture()
    receipt = {"appId": "app", "artifactId": "draft", "buildRegistryId": "build", "version": 1,
               "archiveSha256": "f" * 64, "ownerSubject": "owner"}
    actor = {"username": "fixture-owner", "password": "never-echo-this", "subject": "owner"}
    exact = "a" * 64

    def runner(args, **kwargs):
        if args[0] == "create" and fail_stage == "attach":
            assert "never-echo-this" not in str(args)
            return SimpleNamespace(stdout=exact)
        if args[0] == "start":
            assert kwargs["input"].endswith("\n")
            assert json.loads(kwargs["input"])["actor"]["password"] == actor["password"]
            raise subprocess.CalledProcessError(23, args, stderr=(
                '{"phase":"signed_callback","status":"failed"}\n'
                '{"phase":"never-echo-this","status":"failed"}'))
        if args[0] == "create":
            raise subprocess.CalledProcessError(23, args, stderr="never-echo-this")
        raise subprocess.CalledProcessError(81, args)

    with pytest.raises(subprocess.CalledProcessError) as caught:
        run_callback(runner, receipt=receipt, active_preview=receipt, actor=actor,
                     issuer="http://127.0.0.1:18182/realms/native-fixture", **inputs)
    assert caught.value.returncode == 23
    output = capsys.readouterr().out
    assert f"container_{fail_stage} result=failed" in output
    assert "container_cleanup result=failed" in output
    assert ("signed_callback result=failed" in output) == (fail_stage == "attach")
    assert "never-echo-this" not in output
