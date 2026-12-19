"""Keyless export-boot guards; fake Docker never starts infrastructure."""
from __future__ import annotations

import copy
import json
import subprocess

import pytest

from factory_app.workflows.AppGenerator.tools.deployment_contract import (
    generate_deployment_artifacts,
)
from mozaiksai.core.runtime.app.provenance import (
    AppProvenanceRuntime,
    build_default_app_provenance,
    dump_app_provenance_yaml,
    set_app_provenance_runtime,
)
from mozaiksai.source_revision import runtime_requirement
from scripts import keyless_reading_list_boot as boot

SOURCE = "0a80b92e47e61f016e6d44197956f17944bed5f9"
EXPECTED_BUILD_CONTEXT = (
    "python:3.13-slim=docker-image://public.ecr.aws/docker/library/python"
    "@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
)
MONGO, IDENTITY, NETWORK, APP = (char * 64 for char in "abde")
IMAGE = "sha256:" + "c" * 64


@pytest.fixture
def export(tmp_path):
    root = tmp_path / "export"
    root.mkdir()
    files = {
        "app/app.json": json.dumps({"appId": "reading-list-keyless", "authRequired": True}),
        "requirements.txt": runtime_requirement(SOURCE) + "\n",
        "provenance.yaml": set_app_provenance_runtime(
            dump_app_provenance_yaml(build_default_app_provenance(app_kind="generated", created_mode="factory")),
            AppProvenanceRuntime(revision=SOURCE, source="pinned"),
        ),
        "Dockerfile": generate_deployment_artifacts(
            app_id="reading-list-keyless", deployment_profile="production_container", auth_required=True,
        )["artifacts"]["Dockerfile"],
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(content)
    return root, boot._hashes(root)


@pytest.fixture
def state():
    return {"status": "ready", "run_id": "community-fixture-123", "app_id": "reading-list-keyless",
            "auth_issuer": "http://127.0.0.1:28443/realms/common-ground", "audience": "common-ground-api",
            "containers": {"mongo": MONGO, "identity": IDENTITY}, "runtime_database": "common_ground_acceptance"}


class FakeDocker:
    def __init__(self, state, hashes):
        self.calls = []
        self.hashes = hashes
        self.images, self.networks = {}, {}
        self.containers = {
            cid: {"Id": cid, "Config": {"Labels": {boot.PARENT_LABEL: state["run_id"]}},
                  "State": {"Running": True}, "NetworkSettings": {"Networks": {"parent": {"NetworkID": "f" * 64}}}}
            for cid in (MONGO, IDENTITY)
        }
        self.timeout_build = False
        self.pinned_base_unavailable = False
        self.extra_app_network = False
        self.created_environment = {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def inspect(self, kind, ref, *, missing=False):
        resources = {"image": self.images, "network": self.networks, "container": self.containers}[kind]
        for item in resources.values():
            if ref == item["Id"] or ref == item.get("Name") or ref in (item.get("RepoTags") or []):
                return copy.deepcopy(item)
        if not missing:
            raise boot.BootExportError("fake resource missing")
        return None

    @staticmethod
    def values(args, flag):
        return [args[index + 1] for index, item in enumerate(args[:-1]) if item == flag]

    def run(self, *args, timeout=30):
        self.calls.append(args)
        if args[0] == "build":
            if self.timeout_build:
                raise subprocess.TimeoutExpired("docker build", timeout)
            if self.pinned_base_unavailable:
                raise boot.BootExportError("Pinned base unavailable")
            tag, = self.values(args, "--tag")
            self.images[IMAGE] = {
                "Id": IMAGE, "RepoTags": [tag], "Config": {
                    "Labels": dict(item.split("=", 1) for item in self.values(args, "--label")),
                    "WorkingDir": "/app", "User": "10001:10001", "Env": [],
                    "Cmd": ["mozaiks", "serve", ".", "--host", "platform", "--listen", "0.0.0.0", "--port", "8000"],
                },
            }
            return "built"
        if args[:2] == ("network", "create"):
            self.networks[NETWORK] = {
                "Id": NETWORK, "Name": args[-1], "Internal": True, "Driver": "bridge", "Containers": {},
                "Labels": dict(item.split("=", 1) for item in self.values(args, "--label")),
                "IPAM": {"Config": [{"Subnet": "172.30.0.0/24"}]},
            }
            return NETWORK
        if args[:2] == ("network", "connect"):
            net, cid = args[-2:]
            name = self.networks[net]["Name"]
            self.containers[cid]["NetworkSettings"]["Networks"][name] = {"NetworkID": net, "IPAddress": "172.30.0.2"}
            self.networks[net]["Containers"][cid] = {}
            return ""
        if args[0] == "create":
            name, = self.values(args, "--name")
            net, = self.values(args, "--network")
            self.created_environment = dict(item.split("=", 1) for item in self.values(args, "--env"))
            self.containers[APP] = {
                "Id": APP, "Name": name, "Image": args[-1],
                "Config": {"Labels": dict(item.split("=", 1) for item in self.values(args, "--label"))},
                "State": {"Running": False}, "HostConfig": {"PortBindings": {}},
                "NetworkSettings": {"Ports": {"8000/tcp": None}, "Networks": {
                    self.networks[net]["Name"]: {"NetworkID": net, "IPAddress": "172.30.0.4"}}},
            }
            self.networks[net]["Containers"][APP] = {}
            return APP
        if args[0] == "start":
            self.containers[args[1]]["State"]["Running"] = True
            if self.extra_app_network:
                self.containers[APP]["NetworkSettings"]["Networks"]["external"] = {"NetworkID": "9" * 64}
            return args[1]
        if args[0] == "exec":
            assert args[1] == APP and args[2:5] == ("python", "-I", "-c")
            return json.dumps(self.hashes)
        if args[0] == "rm":
            cid = args[-1]
            self.containers.pop(cid)
            for net in self.networks.values():
                net["Containers"].pop(cid, None)
            return cid
        if args[:2] == ("network", "disconnect"):
            net, cid = args[-2:]
            self.containers[cid]["NetworkSettings"]["Networks"].pop(self.networks[net]["Name"])
            self.networks[net]["Containers"].pop(cid)
            return ""
        if args[:2] == ("network", "rm"):
            assert not self.networks[args[-1]]["Containers"]
            self.networks.pop(args[-1])
            return ""
        if args[:2] == ("image", "rm"):
            self.images.pop(args[-1])
            return ""
        raise AssertionError(args)


@pytest.fixture
def driver(monkeypatch, state, export):
    fake = FakeDocker(state, export[1])
    monkeypatch.setattr(boot, "_Docker", lambda: fake)
    monkeypatch.setattr(boot, "_http", lambda _url, payload=None: (200, {"status": "ready"}) if payload is None else (401, None))
    return fake


def execute(export, state, tmp_path):
    return boot.boot_export(export[0], source_sha=SOURCE, canonical_hashes=export[1], state=state,
                            evidence=tmp_path / "evidence")


def test_builds_unchanged_export_and_isolates_then_cleans_only_owned_resources(export, state, driver, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-inherit")
    before = boot._hashes(export[0])
    result = execute(export, state, tmp_path)
    assert result["status"] == "passed" and result["cleanup"]["verified"]
    assert result["canonical_hashes_verified"] and result["unauthenticated_book_status"] == 401
    assert result["signed_in_browser"] == "not_run" and result["persisted_records"] == "not_checked"
    assert boot._hashes(export[0]) == before
    assert set(driver.containers) == {MONGO, IDENTITY} and not driver.images and not driver.networks
    assert all(set(item["NetworkSettings"]["Networks"]) == {"parent"} for item in driver.containers.values())
    env = driver.created_environment
    assert env["AUTH_ENABLED"] == "true" and env["AUTH_ISSUER"] == state["auth_issuer"]
    assert env["AUTH_JWKS_URL"] == "http://identity:8080/realms/common-ground/protocol/openid-connect/certs"
    assert env["MONGO_URI"].startswith("mongodb://mongo:27017/") and "OPENAI_API_KEY" not in env
    assert "MOZAIKS_APP_DATA_DATABASE_NAME" not in env
    create, = [call for call in driver.calls if call[0] == "create"]
    assert "--publish" not in create and "--privileged" not in create and "--mount" not in create
    assert create[-1] == IMAGE
    build, = [call for call in driver.calls if call[0] == "build"]
    assert build[-1] == str(export[0]) and "--pull=false" in build
    assert driver.values(build, "--build-context") == [EXPECTED_BUILD_CONTEXT]
    assert result["build_context"] == EXPECTED_BUILD_CONTEXT
    recorded = json.loads((tmp_path / "evidence/boot-export.json").read_text())
    assert recorded["build_context"] == EXPECTED_BUILD_CONTEXT


def test_unavailable_immutable_base_never_falls_back_or_rewrites_export(export, state, driver, tmp_path):
    driver.pinned_base_unavailable = True
    before = boot._hashes(export[0])
    with pytest.raises(boot.BootExportError) as raised:
        execute(export, state, tmp_path)
    builds = [call for call in driver.calls if call[0] == "build"]
    assert len(builds) == 1
    assert driver.values(builds[0], "--build-context") == [EXPECTED_BUILD_CONTEXT]
    assert "--pull=false" in builds[0] and builds[0][-1] == str(export[0])
    assert not any(call[0] in {"pull", "create", "start"} for call in driver.calls)
    assert boot._hashes(export[0]) == before
    assert raised.value.receipt["status"] == "failed"
    assert raised.value.receipt["build_context"] == EXPECTED_BUILD_CONTEXT
    recorded = json.loads((tmp_path / "evidence/boot-export.json").read_text())
    assert recorded["build_context"] == EXPECTED_BUILD_CONTEXT


@pytest.mark.parametrize("change", ["content", "extra", "pin", "auth"])
def test_refuses_changed_or_unpinned_export_before_docker(export, state, tmp_path, monkeypatch, change):
    root, hashes = export
    if change == "content":
        (root / "Dockerfile").write_text("changed")
    elif change == "extra":
        (root / "unexpected.txt").write_text("extra")
    elif change == "pin":
        (root / "requirements.txt").write_text(runtime_requirement("f" * 40))
        hashes.update(boot._hashes(root))
    else:
        (root / "app/app.json").write_text(json.dumps({"appId": "reading-list-keyless", "authRequired": False}))
        hashes.update(boot._hashes(root))
    monkeypatch.setattr(boot, "_Docker", lambda: pytest.fail("Docker must not be reached"))
    with pytest.raises(boot.BootExportError) as raised:
        execute(export, state, tmp_path)
    assert raised.value.receipt["status"] == "failed"
    assert json.loads((tmp_path / "evidence/boot-export.json").read_text())["status"] == "failed"


def test_foreign_parent_is_never_connected_or_removed(export, state, driver, tmp_path):
    driver.containers[MONGO]["Config"]["Labels"][boot.PARENT_LABEL] = "someone-else"
    with pytest.raises(boot.BootExportError):
        execute(export, state, tmp_path)
    assert driver.calls == []
    assert set(driver.containers) == {MONGO, IDENTITY}


def test_extra_app_network_refuses_http_and_still_cleans(export, state, driver, tmp_path, monkeypatch):
    driver.extra_app_network = True
    monkeypatch.setattr(boot, "_http", lambda *_: pytest.fail("Unverified network must not receive HTTP"))
    with pytest.raises(boot.BootExportError) as raised:
        execute(export, state, tmp_path)
    assert raised.value.receipt["cleanup"]["verified"]
    assert set(driver.containers) == {MONGO, IDENTITY} and not driver.networks


def test_missing_auth_gate_fails_instead_of_claiming_boot_acceptance(export, state, driver, tmp_path, monkeypatch):
    monkeypatch.setattr(boot, "_http", lambda _url, payload=None: (200, {"status": "ready"}))
    with pytest.raises(boot.BootExportError) as raised:
        execute(export, state, tmp_path)
    assert raised.value.receipt["unauthenticated_book_status"] == 200
    assert raised.value.receipt["cleanup"]["verified"]


def test_image_byte_drift_fails_and_cleans(export, state, driver, tmp_path):
    driver.hashes = {**export[1], "Dockerfile": "0" * 64}
    with pytest.raises(boot.BootExportError) as raised:
        execute(export, state, tmp_path)
    assert "canonical_hashes_verified" not in raised.value.receipt
    assert raised.value.receipt["cleanup"]["verified"]


def test_mutation_timeout_remains_unverified_even_if_named_image_is_absent(export, state, driver, tmp_path):
    driver.timeout_build = True
    with pytest.raises(boot.BootExportError) as raised:
        execute(export, state, tmp_path)
    cleanup = raised.value.receipt["cleanup"]
    assert cleanup["pending_mutations"] == ["build"] and not cleanup["verified"]
    recorded = json.loads((tmp_path / "evidence/boot-export.json").read_text())
    assert recorded["cleanup"] == cleanup and recorded["resources"]["names"]["image"]


def test_changed_image_owner_is_not_removed_and_cleanup_fails_closed(export, state, driver, tmp_path, monkeypatch):
    def http(_url, payload=None):
        if payload is not None:
            driver.images[IMAGE]["Config"]["Labels"][boot.OWNER_LABEL] = "changed-owner"
        return (200, {"status": "ready"}) if payload is None else (403, None)
    monkeypatch.setattr(boot, "_http", http)
    with pytest.raises(boot.BootExportError) as raised:
        execute(export, state, tmp_path)
    assert IMAGE in driver.images and not raised.value.receipt["cleanup"]["verified"]
    assert not any(call[:2] == ("image", "rm") for call in driver.calls)


def test_docker_cli_uses_local_endpoint_and_no_ambient_credentials(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://remote.invalid:2375")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-inherit")
    captured = {}
    def run(command, **kwargs):
        captured.update(command=command, env=kwargs["env"])
        return subprocess.CompletedProcess(command, 0, "ok", "")
    monkeypatch.setattr(boot.subprocess, "run", run)
    with boot._Docker() as docker:
        assert docker.run("version") == "ok"
    assert captured["command"][3:5] == ["--host", "unix:///var/run/docker.sock"]
    assert "DOCKER_HOST" not in captured["env"] and "OPENAI_API_KEY" not in captured["env"]


@pytest.mark.parametrize("message,missing", [
    ("Error response from daemon: network owned-name not found", True),
    ("Error: No such object: owned-name", True),
    ("Cannot connect to Docker daemon", False),
])
def test_inspect_distinguishes_missing_resource_from_unavailable_engine(monkeypatch, message, missing):
    monkeypatch.setattr(boot.subprocess, "run", lambda command, **kwargs:
                        subprocess.CompletedProcess(command, 1, "", message))
    with boot._Docker() as docker:
        if missing:
            assert docker.inspect("network", "owned-name", missing=True) is None
        else:
            with pytest.raises(boot.BootExportError):
                docker.inspect("network", "owned-name", missing=True)
