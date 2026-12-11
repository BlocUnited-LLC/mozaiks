import json
from types import SimpleNamespace

import pytest

from isolated_preview import GATEWAY, LABEL
from ubuntu_job import run_owned


@pytest.mark.parametrize("fail", [None, "keycloak_readiness", "peer_mongo_readiness", "host_mongo_readiness", "draft_seed", "callback_boot"])
@pytest.mark.parametrize("cleanup_error", [False, True])
def test_job_provisions_handoffs_runs_boot_and_cleans_after_setup_failure(tmp_path, fail, monkeypatch, capsys, cleanup_error):
    import subprocess
    import ubuntu_job
    from keycloak_fixture import keycloak_command
    monkeypatch.setattr(ubuntu_job, "keycloak_command", lambda **values: keycloak_command(
        **{**values, "private_realm_path": "/tmp/synthetic-fixture/realm.json"}))
    times = iter(range(0, 1000, 31))
    monkeypatch.setattr(ubuntu_job, "monotonic", lambda: next(times))
    labels = []
    containers = {}
    network = "f" * 64
    network_live = True
    cleanup_started = False
    calls = []

    def run(args, timeout):
        nonlocal network_live, cleanup_started
        assert timeout <= 15
        if args[:2] == ["network", "create"]:
            assert "--internal" in args
            labels.append(args[-1])
            value = network
        elif args[:2] == ["network", "inspect"]:
            value = json.dumps([{"Id": network, "Internal": True, "EnableIPv6": False,
                                 "Labels": {LABEL: labels[0]}, "Options": {GATEWAY: "isolated"}}])
        elif args[0] == "create":
            if args[args.index("--name") + 1].endswith("-db"):
                assert args[args.index("--user") + 1] == "999:999"
                assert "--cap-drop=ALL" in args and "--publish" not in args
                assert {item.split(":")[0] for item in args if "uid=999,gid=999,mode=0700" in item} == {"/data/db", "/data/configdb"}
            cid = str(len(containers) + 1) * 64
            containers[cid] = labels[0]
            value = cid
        elif args[0] == "start":
            value = args[1]
        elif args[:2] == ["container", "inspect"]:
            item = args[-1]
            value = json.dumps([{"Id": item, "Config": {"Labels": {LABEL: containers[item]}},
                                 "State": {"Running": False, "ExitCode": 73}}])
        elif args[0] == "exec":
            assert args[1] in containers
            if "mongosh" in args:
                assert args[args.index("--host") + 1] == "127.0.0.1"
                assert args[args.index("--port") + 1] == "27017"
            failed_peer = {"keycloak_readiness": "1", "peer_mongo_readiness": "2", "host_mongo_readiness": "3"}.get(fail)
            if failed_peer and args[1] == failed_peer * 64:
                raise subprocess.CalledProcessError(73, ["never-print-this-command"])
            value = ""
        elif args[0] == "ps":
            if cleanup_error and cleanup_started:
                raise subprocess.CalledProcessError(81, ["never-print-this-command"])
            cleanup_started = True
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
        if fail == ("draft_seed" if args[:2] == ["-m", "pytest"] else "callback_boot"):
            raise subprocess.CalledProcessError(73, ["never-print-this-command"])
        inventory = json.loads((tmp_path / "reading-owned-inventory.json").read_text())
        owner = json.loads((tmp_path / "reading-synthetic-owner.json").read_text())
        session = json.loads((tmp_path / "owner-session.json").read_text())
        assert inventory["networkId"] == network
        assert session["subject"] == owner["subject"]
        assert owner["email"].endswith("@example.test")

    kwargs = {name: "sha256:" + "a" * 64 for name in
              ("preview_image", "browser_image", "keycloak_image", "mongo_image")}
    if fail:
        with pytest.raises(subprocess.CalledProcessError):
            run_owned(tmp_path, runner=run, python=invoke, **kwargs)
        log = capsys.readouterr().out
        assert f"phase={fail} result=failed class=command_exit exit=73" in log
        assert "never-print-this-command" not in log
        if fail == "peer_mongo_readiness":
            assert "peer_mongo_running=false exit=73" in log
        if cleanup_error:
            assert "phase=owned_cleanup result=failed class=command_exit exit=81" in log
        else:
            assert "fixture_owned_cleanup=passed" in log
    else:
        if cleanup_error:
            with pytest.raises(subprocess.CalledProcessError) as caught:
                run_owned(tmp_path, runner=run, python=invoke, **kwargs)
            assert caught.value.returncode == 81
        else:
            run_owned(tmp_path, runner=run, python=invoke, **kwargs)
        assert calls[0][0][:2] == ["-m", "pytest"]
        assert calls[1][0][0].endswith("boot_callback.py")
    assert not containers and not network_live

def test_stage_receipts_allowlist_drops_paths_and_arbitrary_child_logs():
    from ubuntu_job import safe_callback_receipts

    source = "\n".join([
        "reading_plan_callback_stage=entry_imports",
        "reading_plan_callback_stage=issuer_stage",
        "reading_plan_callback_stage=private/path",
        "reading_plan_fixture_boot=failed category=ModuleNotFoundError",
        "reading_plan_fixture_boot=failed category=CalledProcessError private-output",
        "full raw child output",
    ])
    assert list(safe_callback_receipts(source)) == [
        "reading_plan_callback_stage=entry_imports",
        "reading_plan_callback_stage=issuer_stage",
        "reading_plan_fixture_boot=failed category=ModuleNotFoundError",
    ]
