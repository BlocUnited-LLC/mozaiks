import json
from types import SimpleNamespace

import pytest

from isolated_preview import GATEWAY, LABEL
from ubuntu_job import run_owned


@pytest.mark.parametrize("fail", [False, True])
def test_job_provisions_handoffs_runs_boot_and_cleans_after_setup_failure(tmp_path, fail, monkeypatch):
    import ubuntu_job
    from keycloak_fixture import keycloak_command
    monkeypatch.setattr(ubuntu_job, "keycloak_command", lambda **values: keycloak_command(
        **{**values, "private_realm_path": "/tmp/synthetic-fixture/realm.json"}))
    labels = []
    containers = {}
    network = "f" * 64
    network_live = True
    calls = []

    def run(args, timeout):
        nonlocal network_live
        assert timeout <= 15
        if args[:2] == ["network", "create"]:
            assert "--internal" in args
            labels.append(args[-1])
            value = network
        elif args[:2] == ["network", "inspect"]:
            value = json.dumps([{"Id": network, "Internal": True, "EnableIPv6": False,
                                 "Labels": {LABEL: labels[0]}, "Options": {GATEWAY: "isolated"}}])
        elif args[0] == "create":
            cid = str(len(containers) + 1) * 64
            containers[cid] = labels[0]
            value = cid
        elif args[0] == "start":
            if fail and len(containers) == 2:
                raise RuntimeError("simulated peer startup failure")
            value = args[1]
        elif args[:2] == ["container", "inspect"]:
            item = args[-1]
            value = json.dumps([{"Id": item, "Config": {"Labels": {LABEL: containers[item]}}}])
        elif args[0] == "exec":
            assert args[1] in containers
            value = ""
        elif args[0] == "ps":
            value = "\n".join(containers)
        elif args[0] == "rm":
            containers.pop(args[-1])
            value = ""
        elif args[:2] == ["network", "rm"]:
            network_live = False
            value = network
        elif args[:2] == ["network", "ls"]:
            value = network if network_live else ""
        else:
            raise AssertionError(args)
        return SimpleNamespace(stdout=value)

    def invoke(args, timeout):
        calls.append((args, timeout))
        inventory = json.loads((tmp_path / "reading-owned-inventory.json").read_text())
        owner = json.loads((tmp_path / "reading-synthetic-owner.json").read_text())
        session = json.loads((tmp_path / "owner-session.json").read_text())
        assert inventory["networkId"] == network
        assert session["subject"] == owner["subject"]
        assert owner["email"].endswith("@example.test")

    kwargs = {name: "sha256:" + "a" * 64 for name in
              ("preview_image", "browser_image", "keycloak_image", "mongo_image")}
    if fail:
        with pytest.raises(RuntimeError, match="peer startup"):
            run_owned(tmp_path, runner=run, python=invoke, **kwargs)
        assert not calls
    else:
        run_owned(tmp_path, runner=run, python=invoke, **kwargs)
        assert calls[0][0][:2] == ["-m", "pytest"]
        assert calls[1][0][0].endswith("boot_callback.py")
    assert not containers and not network_live
