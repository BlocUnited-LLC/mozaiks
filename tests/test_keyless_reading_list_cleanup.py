"""Outer cleanup tests use fake Docker only; no service or browser is started."""
from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

import pytest

from scripts.ci import keyless_reading_list_cleanup as clean

OWNER, BOOT_OWNER = "1" * 32, "2" * 32
CANDIDATE, CONTROL = "03034d825be3bf6f37b2a36020442b8d6a78a3c9", "3" * 40
MONGO, IDENTITY, APP, NET = (char * 64 for char in "abcd")
MONGO_IMAGE, IDENTITY_IMAGE, BOOT_IMAGE, PREVIEW_IMAGE = ("sha256:" + char * 64 for char in "ef01")
RUN = "community-123456789abc"
PREFIX = "mozaiks-reading-list-boot-" + BOOT_OWNER
PREVIEW = "mozaiks-reading-list-preview:" + OWNER


def write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


class Docker:
    def __init__(self):
        self.calls = []
        self.resources = {"container": {}, "network": {}, "image": {}}
        self.fail_inspect = None
        self.fail_remove = None

    def __call__(self, *args):
        self.calls.append(args)
        if args[1] == "inspect":
            kind, _, ref = args
            if ref == self.fail_inspect:
                raise subprocess.CalledProcessError(1, args, stderr="daemon unavailable SECRET")
            for info in self.resources[kind].values():
                if ref in (info["Id"], info.get("Name"), str(info.get("Name", "")).lstrip("/"),
                           *(info.get("RepoTags") or [])):
                    return json.dumps([copy.deepcopy(info)])
            raise subprocess.CalledProcessError(1, args, stderr="Error response from daemon: No such object: " + ref)
        if args[0] == "rm":
            cid = args[-1]
            if cid == self.fail_remove:
                raise subprocess.TimeoutExpired(args, 1, stderr="SECRET")
            self.resources["container"].pop(cid)
            for network in self.resources["network"].values():
                network["Containers"].pop(cid, None)
            return cid
        if args[:2] == ("network", "disconnect"):
            nid, cid = args[-2:]
            self.resources["container"][cid]["NetworkSettings"]["Networks"].pop(PREFIX)
            self.resources["network"][nid]["Containers"].pop(cid)
            return ""
        if args[:2] == ("network", "rm"):
            assert self.resources["network"][args[-1]]["Containers"] == {}
            self.resources["network"].pop(args[-1])
            return ""
        if args[:2] == ("image", "rm"):
            self.resources["image"].pop(args[-1])
            return ""
        raise AssertionError(args)

    def mutations(self):
        return [call for call in self.calls if len(call) < 2 or call[1] != "inspect"]


def image(identity, name, labels):
    return {"Id": identity, "RepoTags": [name], "RepoDigests": [], "Config": {"Labels": labels}}


@pytest.fixture
def scenario(tmp_path):
    root = tmp_path / "outer"
    root.mkdir()
    state_path = root / "candidate/.local/evidence/community-env" / ("reading-list-" + "4" * 32) / "environment.json"
    boot_path = root / "run/boot/boot-export.json"
    ledger = {"owner": OWNER, "source": clean.SOURCE, "candidate": CANDIDATE, "control": CONTROL,
              "phase": "run", "run_started": True, "child_settled": True, "child_returncode": 0,
              "images": {"mongo": {"id": MONGO_IMAGE, "reference": "mongo@" + MONGO_IMAGE},
                         "identity": {"id": IDENTITY_IMAGE, "reference": "identity@" + IDENTITY_IMAGE}},
              "preview": {"name": PREVIEW, "id": PREVIEW_IMAGE, "pending": False},
              "publication_manifest": {}, "artifact_continuity": True}
    state = {"run_id": RUN, "source_sha": CANDIDATE, "app_id": "reading-list-keyless",
             "containers": {"mongo": MONGO, "identity": IDENTITY},
             "images": {"mongo": MONGO_IMAGE, "identity": IDENTITY_IMAGE},
             "users": [{"username": "fixture", "password": "PRIVATE_SECRET"}]}
    boot = {"source_sha": clean.SOURCE, "owner": BOOT_OWNER,
            "resources": {"names": {"image": "mozaiks-reading-list-boot:" + BOOT_OWNER,
                                      "network": PREFIX, "container": PREFIX},
                          "image_id": BOOT_IMAGE, "network_id": NET, "container_id": APP},
            "cleanup": {"verified": False, "errors": [], "pending_mutations": []}}
    write(root / "ledger.json", ledger)
    write(state_path, state)
    write(boot_path, boot)
    docker = Docker()
    for kind, cid in state["containers"].items():
        docker.resources["container"][cid] = {
            "Id": cid, "Name": f"/{RUN}-{kind}", "Image": state["images"][kind],
            "Config": {"Labels": {clean.PARENT_LABEL: RUN}},
            "NetworkSettings": {"Networks": {"bridge": {"NetworkID": "9" * 64}, PREFIX: {"NetworkID": NET}}},
        }
    labels = {clean.BOOT_LABEL: BOOT_OWNER, clean.SOURCE_LABEL: clean.SOURCE}
    docker.resources["container"][APP] = {
        "Id": APP, "Name": "/" + PREFIX, "Image": BOOT_IMAGE, "Config": {"Labels": labels.copy()},
        "NetworkSettings": {"Networks": {PREFIX: {"NetworkID": NET}}},
    }
    docker.resources["network"][NET] = {
        "Id": NET, "Name": PREFIX, "Internal": True, "Driver": "bridge", "Labels": labels.copy(),
        "Containers": {cid: {} for cid in (MONGO, IDENTITY, APP)},
    }
    docker.resources["image"][BOOT_IMAGE] = image(BOOT_IMAGE, boot["resources"]["names"]["image"], labels.copy())
    docker.resources["image"][PREVIEW_IMAGE] = image(PREVIEW_IMAGE, PREVIEW,
        {clean.HOST_LABEL: OWNER, clean.SOURCE_LABEL: clean.SOURCE})
    for key in (MONGO_IMAGE, IDENTITY_IMAGE):
        docker.resources["image"][key] = image(key, "shared-input:" + key[-4:], {})
    return root, ledger, state, boot, state_path, boot_path, docker


def test_success_checks_registered_ids_and_removes_only_owned_resources(scenario):
    root, _, _, _, _, _, docker = scenario
    result = clean.cleanup(root, docker)
    assert result == {"verified": True, "errors": [], "pending_mutations": 0, "checked_resources": 6}
    assert docker.resources["container"] == {} and docker.resources["network"] == {}
    assert set(docker.resources["image"]) == {MONGO_IMAGE, IDENTITY_IMAGE}
    assert not any("prune" in call or call[:2] == ("volume", "rm") for call in docker.calls)
    assert {call for call in docker.mutations() if "--volumes" in call} == {
        ("rm", "--force", "--volumes", MONGO), ("rm", "--force", "--volumes", IDENTITY),
    }
    assert all(call[-1] not in {MONGO_IMAGE, IDENTITY_IMAGE} for call in docker.mutations())


def test_absence_is_independently_inspected_even_after_normal_cleanup(scenario):
    root, _, _, _, _, _, docker = scenario
    docker.resources["container"].clear()
    docker.resources["network"].clear()
    for key in (BOOT_IMAGE, PREVIEW_IMAGE):
        docker.resources["image"].pop(key)
    result = clean.cleanup(root, docker)
    assert result["verified"] and result["checked_resources"] == 6
    assert not docker.mutations()
    assert ("container", "inspect", MONGO) in docker.calls and ("container", "inspect", IDENTITY) in docker.calls


def test_already_removed_parents_do_not_block_owned_boot_cleanup(scenario):
    root, _, _, _, _, _, docker = scenario
    for cid in (MONGO, IDENTITY):
        docker.resources["container"].pop(cid)
        docker.resources["network"][NET]["Containers"].pop(cid)
    result = clean.cleanup(root, docker)
    assert result["verified"] and result["checked_resources"] == 6
    assert not any(call[:2] == ("network", "disconnect") for call in docker.calls)


@pytest.mark.parametrize("target", ["parent", "container", "network", "image", "preview"])
def test_changed_labels_are_not_removed(scenario, target):
    root, _, _, _, _, _, docker = scenario
    kind, key, label = {
        "parent": ("container", MONGO, clean.PARENT_LABEL),
        "container": ("container", APP, clean.BOOT_LABEL),
        "network": ("network", NET, clean.BOOT_LABEL),
        "image": ("image", BOOT_IMAGE, clean.BOOT_LABEL),
        "preview": ("image", PREVIEW_IMAGE, clean.HOST_LABEL),
    }[target]
    info = docker.resources[kind][key]
    labels = info["Labels"] if kind == "network" else info["Config"]["Labels"]
    labels[label] = "foreign"
    result = clean.cleanup(root, docker)
    assert not result["verified"] and key in docker.resources[kind]
    assert not any(call[-1] == key for call in docker.mutations())


@pytest.mark.parametrize("kind,key", [("container", APP), ("network", NET), ("image", BOOT_IMAGE), ("image", PREVIEW_IMAGE)])
def test_name_reused_for_another_id_is_not_adopted(scenario, kind, key):
    root, _, _, _, _, _, docker = scenario
    original = docker.resources[kind].pop(key)
    foreign_id = ("sha256:" if kind == "image" else "") + "8" * 64
    original["Id"] = foreign_id
    docker.resources[kind][foreign_id] = original
    result = clean.cleanup(root, docker)
    assert not result["verified"] and foreign_id in docker.resources[kind]
    assert not any(call[-1] == foreign_id for call in docker.mutations())


@pytest.mark.parametrize("key", [BOOT_IMAGE, PREVIEW_IMAGE])
@pytest.mark.parametrize("reference", ["tag", "digest"])
def test_extra_image_tags_or_digest_prevent_removal(scenario, key, reference):
    root, _, _, _, _, _, docker = scenario
    if reference == "tag":
        docker.resources["image"][key]["RepoTags"].append("somebody-else:shared")
    else:
        docker.resources["image"][key]["RepoDigests"].append("somebody-else@sha256:" + "9" * 64)
    result = clean.cleanup(root, docker)
    assert not result["verified"] and key in docker.resources["image"]
    assert not any(call[-1] == key for call in docker.mutations())


def test_unknown_network_endpoint_preserved_without_disconnects(scenario):
    root, _, _, _, _, _, docker = scenario
    foreign = "7" * 64
    docker.resources["network"][NET]["Containers"][foreign] = {}
    before = copy.deepcopy(docker.resources["network"][NET])
    result = clean.cleanup(root, docker)
    assert not result["verified"] and docker.resources["network"][NET] == before
    assert not any(call[0] == "rm" or call[0] == "network" for call in docker.mutations())


def test_wrong_parent_attachment_is_not_disconnected(scenario):
    root, _, _, _, _, _, docker = scenario
    docker.resources["container"][MONGO]["NetworkSettings"]["Networks"][PREFIX]["NetworkID"] = "6" * 64
    result = clean.cleanup(root, docker)
    assert not result["verified"] and MONGO in docker.resources["container"]
    assert not any(call[:2] == ("network", "disconnect") for call in docker.calls)


@pytest.mark.parametrize("field", ["image_id", "network_id", "container_id"])
def test_owned_name_without_registered_id_is_not_adopted(scenario, field):
    root, _, _, boot, _, boot_path, docker = scenario
    boot["resources"].pop(field)
    write(boot_path, boot)
    result = clean.cleanup(root, docker)
    assert not result["verified"] and APP in docker.resources["container"] and NET in docker.resources["network"]
    assert not any(call[0] == "rm" or call[0] == "network" for call in docker.mutations())


@pytest.mark.parametrize("pending", ["preview", "boot", "child"])
def test_pending_or_unsettled_is_unverified_even_if_everything_is_absent(scenario, pending):
    root, ledger, _, boot, _, boot_path, docker = scenario
    if pending == "preview":
        ledger["preview"]["pending"] = True
    elif pending == "boot":
        boot["cleanup"]["pending_mutations"] = ["container_create"]
    else:
        ledger["child_settled"] = False
    write(root / "ledger.json", ledger)
    write(boot_path, boot)
    for kind in ("container", "network", "image"):
        docker.resources[kind].clear()
    result = clean.cleanup(root, docker)
    assert not result["verified"] and result["pending_mutations"] == 1
    assert not docker.mutations()


@pytest.mark.parametrize("missing", ["partial", "missing", "ambiguous"])
def test_community_incomplete_inventory_cannot_prove_parent_absence(scenario, missing):
    root, _, state, _, state_path, _, docker = scenario
    if missing == "partial":
        state["containers"].pop("identity")
        write(state_path, state)
    elif missing == "missing":
        state_path.unlink()
    else:
        write(state_path.parent.parent / ("reading-list-" + "5" * 32) / "environment.json", state)
    docker.resources["container"].clear()
    result = clean.cleanup(root, docker)
    assert not result["verified"]
    assert not any(call[0] == "rm" or call[0] == "network" for call in docker.mutations())


def test_known_not_started_boot_is_the_only_acceptable_missing_boot(scenario):
    root, _, _, _, _, boot_path, docker = scenario
    boot_path.unlink()
    boot_path.parent.rmdir()
    write(root / "run/receipt.json", {"legs": {"exported_artifact_boot": "not_run"}})
    docker.resources["container"].pop(APP)
    docker.resources["network"].clear()
    docker.resources["image"].pop(BOOT_IMAGE)
    for info in docker.resources["container"].values():
        info["NetworkSettings"]["Networks"].pop(PREFIX)
    result = clean.cleanup(root, docker)
    assert result["verified"] and result["checked_resources"] == 3


def test_missing_boot_evidence_is_not_treated_as_success(scenario):
    root, _, _, _, _, boot_path, docker = scenario
    boot_path.unlink()
    result = clean.cleanup(root, docker)
    assert not result["verified"] and APP in docker.resources["container"] and MONGO in docker.resources["container"]
    assert not any(call[0] == "rm" or call[0] == "network" for call in docker.mutations())


def test_before_candidate_run_no_community_resource_is_removed(scenario):
    root, ledger, _, _, state_path, boot_path, docker = scenario
    ledger.update(run_started=False, child_settled=True, child_returncode=None)
    write(root / "ledger.json", ledger)
    state_path.unlink()
    state_path.parent.rmdir()
    boot_path.unlink()
    boot_path.parent.rmdir()
    result = clean.cleanup(root, docker)
    assert result["verified"] and result["checked_resources"] == 1
    assert set(docker.resources["container"]) == {MONGO, IDENTITY, APP}
    assert not any(call[0] == "rm" or call[0] == "network" for call in docker.mutations())


@pytest.mark.parametrize("path", ["ledger", "community", "boot"])
@pytest.mark.parametrize("raw", ['{"SECRET": 1,"SECRET": 2}', '{"SECRET": NaN}'])
def test_strict_json_refuses_duplicates_and_nonfinite_values_without_public_leak(scenario, path, raw):
    root, _, _, _, state_path, boot_path, docker = scenario
    target = {"ledger": root / "ledger.json", "community": state_path, "boot": boot_path}[path]
    target.write_text(raw)
    result = clean.cleanup(root, docker)
    assert not result["verified"] and result["errors"] == ["invalid_json"]
    assert "SECRET" not in json.dumps(result) and not docker.calls


@pytest.mark.parametrize("path", ["ledger", "community", "boot", "ancestor"])
def test_symlink_paths_are_never_followed(scenario, path, tmp_path):
    root, _, _, _, state_path, boot_path, docker = scenario
    target = {"ledger": root / "ledger.json", "community": state_path, "boot": boot_path,
              "ancestor": state_path.parent}[path]
    destination = tmp_path / "foreign"
    target.rename(destination)
    target.symlink_to(destination, target_is_directory=destination.is_dir())
    result = clean.cleanup(root, docker)
    assert not result["verified"] and result["errors"] == ["unsafe_path"]
    assert not docker.calls


def test_foreign_candidate_or_invalid_ledger_never_reaches_docker(scenario):
    root, ledger, state, _, state_path, _, docker = scenario
    state["source_sha"] = "6" * 40
    write(state_path, state)
    result = clean.cleanup(root, docker)
    assert not result["verified"] and result["errors"] == ["community_source_mismatch"] and not docker.calls
    write(state_path, {**state, "source_sha": CANDIDATE})
    ledger["child_settled"] = 1
    write(root / "ledger.json", ledger)
    result = clean.cleanup(root, docker)
    assert result["errors"] == ["invalid_ledger"] and not docker.calls


def test_daemon_failure_is_not_absence_and_error_output_is_allowlisted(scenario):
    root, _, _, _, _, _, docker = scenario
    docker.fail_inspect = MONGO
    result = clean.cleanup(root, docker)
    assert not result["verified"] and MONGO in docker.resources["container"]
    assert set(result) == {"verified", "errors", "pending_mutations", "checked_resources"}
    assert all(error.isascii() and error.replace("_", "").isalpha() for error in result["errors"])
    assert "SECRET" not in json.dumps(result)


def test_cleanup_timeout_cannot_be_reported_as_absence(scenario):
    root, _, _, _, _, _, docker = scenario
    docker.fail_remove = APP
    result = clean.cleanup(root, docker)
    assert not result["verified"] and APP in docker.resources["container"]
    assert result["pending_mutations"] == 1
    assert not any(call[:2] == ("network", "rm") for call in docker.calls)
    assert ("image", "rm", PREVIEW_IMAGE) not in docker.calls
    assert "SECRET" not in json.dumps(result)


def test_parent_name_reuse_does_not_qualify_as_original_cid_absence(scenario):
    root, _, _, _, _, _, docker = scenario
    info = docker.resources["container"].pop(MONGO)
    foreign_id = "5" * 64
    info["Id"] = foreign_id
    docker.resources["container"][foreign_id] = info
    result = clean.cleanup(root, docker)
    assert not result["verified"] and foreign_id in docker.resources["container"]
    assert not any(call[0] == "rm" or call[0] == "network" for call in docker.mutations())
