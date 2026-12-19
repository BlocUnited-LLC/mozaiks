"""Inspect and remove only the immutable resources registered by one hosted fixture.

The Docker callable is supplied by the outer controller. No files, environment
values or Docker error text are included in the public result. Verification
covers registered container/image/network identities, not an independent volume
inventory. Exact parent removal uses Docker's canonical anonymous-volume cleanup.
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

SOURCE = "d198a6b4d92e421897ca15ca79376c2495cfba48"
HOST_LABEL = "io.mozaiks.reading-list-hosted"
BOOT_LABEL = "io.mozaiks.reading-list-acceptance"
PARENT_LABEL = "io.mozaiks.community-acceptance"
SOURCE_LABEL = "org.mozaiks.source-revision"
HEX32 = re.compile(r"[0-9a-f]{32}")
SHA = re.compile(r"[0-9a-f]{40}")
CID = re.compile(r"[0-9a-f]{64}")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
RUN_ID = re.compile(r"community-[0-9a-f]{12}")
Docker = Callable[..., str]


class _Refusal(ValueError):
    pass


def _require(value: bool, code: str) -> None:
    if not value:
        raise _Refusal(code)


def _match(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    _require(len(result) == len(pairs), "invalid_json")
    return result


def _json(raw: str) -> Any:
    try:
        return json.loads(raw, object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(_Refusal("invalid_json")))
    except (ValueError, TypeError, UnicodeError, RecursionError) as error:
        raise _Refusal("invalid_json") from error


def _safe(path: Path, *, directory: bool = False) -> bool:
    """Reject links and special files at every existing path component."""
    path = Path(os.path.abspath(path))
    parts = path.parts
    current = Path(parts[0])
    for index, part in enumerate(parts[1:], 1):
        current /= part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            return False
        _require(not stat.S_ISLNK(mode), "unsafe_path")
        last = index == len(parts) - 1
        _require(stat.S_ISDIR(mode) if not last or directory else stat.S_ISREG(mode), "unsafe_path")
    return True


def _read(path: Path) -> dict[str, Any] | None:
    if not _safe(path):
        return None
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_size <= 8 * 1024 * 1024, "invalid_json")
        data = _json(stream.read(8 * 1024 * 1024 + 1).decode("utf-8"))
    _require(isinstance(data, dict), "invalid_json")
    return data


def _inspect(docker: Docker, kind: str, ref: str) -> dict[str, Any] | None:
    try:
        rows = _json(docker(kind, "inspect", ref))
    except subprocess.CalledProcessError as error:
        message = error.stderr
        if isinstance(message, bytes):
            message = message.decode("utf-8", errors="replace")
        missing = rf"(?:no such (?:image|container|network|object):\s*{re.escape(ref)}(?:\s|$)|network {re.escape(ref)} not found)"
        if error.returncode == 1 and isinstance(message, str) and re.search(missing, message, re.I):
            return None
        raise _Refusal("docker_inspect_failed") from error
    except _Refusal:
        raise
    except Exception as error:
        raise _Refusal("docker_inspect_failed") from error
    _require(isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict), "docker_inspect_shape")
    return rows[0]


def _labels(info: dict[str, Any], kind: str) -> dict[str, str]:
    config = info if kind == "network" else info.get("Config")
    _require(isinstance(config, dict), "resource_identity")
    labels = config.get("Labels") or {}
    _require(isinstance(labels, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in labels.items()),
             "resource_identity")
    return labels


def _owned(info: dict[str, Any], kind: str, identity: str, labels: dict[str, str], name: str | None = None) -> None:
    _require(info.get("Id") == identity, "resource_identity")
    actual = _labels(info, kind)
    _require(all(actual.get(key) == value for key, value in labels.items()), "resource_identity")
    if name is not None:
        _require(info.get("Name") == ("/" + name if kind == "container" else name), "resource_identity")


def _ledger(value: dict[str, Any]) -> None:
    allowed = {"owner", "source", "candidate", "control", "phase", "images", "preview", "run_started",
               "child_settled", "child_returncode", "publication_manifest", "artifact_continuity", "failure_type", "cleanup"}
    _require(set(value) <= allowed and _match(HEX32, value.get("owner")) and value.get("source") == SOURCE,
             "invalid_ledger")
    _require(_match(SHA, value.get("candidate")) and _match(SHA, value.get("control")), "invalid_ledger")
    _require(type(value.get("run_started")) is bool and type(value.get("child_settled")) is bool, "invalid_ledger")
    _require(value.get("child_returncode") is None or type(value["child_returncode"]) is int, "invalid_ledger")
    if "phase" in value:
        _require(isinstance(value["phase"], str) and len(value["phase"]) <= 80, "invalid_ledger")
    if "artifact_continuity" in value:
        _require(type(value["artifact_continuity"]) is bool, "invalid_ledger")
    for key in ("failure_type",):
        if key in value:
            _require(value[key] is None or isinstance(value[key], str), "invalid_ledger")
    for key in ("cleanup", "publication_manifest"):
        if key in value:
            _require(value[key] is None or isinstance(value[key], (dict, list)), "invalid_ledger")
    images = value.get("images", {})
    _require(isinstance(images, dict) and set(images) <= {"mongo", "identity", "node", "python"}, "invalid_ledger")
    for pin in images.values():
        _require(isinstance(pin, dict) and set(pin) <= {"id", "reference"}, "invalid_ledger")
        _require(pin.get("id") is None or _match(IMAGE, pin["id"]), "invalid_ledger")
        _require(isinstance(pin.get("reference"), str) and len(pin["reference"]) <= 500, "invalid_ledger")
    preview = value.get("preview")
    if preview is not None:
        _require(isinstance(preview, dict) and set(preview) <= {"name", "id", "pending"}, "invalid_ledger")
        _require(preview.get("name") == "mozaiks-reading-list-preview:" + value["owner"]
                 and type(preview.get("pending")) is bool, "invalid_ledger")
        _require(preview.get("id") is None or _match(IMAGE, preview["id"]), "invalid_ledger")


def _community(root: Path, ledger: dict[str, Any], errors: list[str]) -> tuple[str | None, dict[str, str], dict[str, str]]:
    base = root / "candidate/.local/evidence/community-env"
    if not _safe(base, directory=True):
        paths: list[Path] = []
    else:
        paths = []
        for folder in base.iterdir():
            if not folder.name.startswith("reading-list-"):
                continue
            _require(_safe(folder, directory=True), "unsafe_path")
            _require(re.fullmatch(r"reading-list-[0-9a-f]{32}", folder.name) is not None, "invalid_community_state")
            paths.append(folder / "environment.json")
    if not ledger["run_started"]:
        if paths:
            errors.append("community_state_before_run")
        return None, {}, {}
    if len(paths) != 1:
        errors.append("community_state_missing" if not paths else "community_state_ambiguous")
        return None, {}, {}
    state = _read(paths[0])
    if state is None:
        errors.append("community_state_missing")
        return None, {}, {}
    _require(state.get("app_id") == "reading-list-keyless" and _match(RUN_ID, state.get("run_id")),
             "invalid_community_state")
    _require(state.get("source_sha") == ledger["candidate"], "community_source_mismatch")
    containers = state.get("containers")
    _require(isinstance(containers, dict) and set(containers) <= {"mongo", "identity"}
             and all(_match(CID, value) for value in containers.values())
             and len(set(containers.values())) == len(containers), "invalid_community_state")
    if set(containers) != {"mongo", "identity"}:
        errors.append("community_state_partial")
    images = state.get("images", {})
    _require(isinstance(images, dict) and set(images) == {"mongo", "identity"}
             and all(_match(IMAGE, value) for value in images.values()), "invalid_community_state")
    for kind, pin in ledger.get("images", {}).items():
        if kind in images:
            _require(images[kind] == pin.get("id"), "community_image_mismatch")
    return state["run_id"], containers, images


def _boot(root: Path, ledger: dict[str, Any], errors: list[str]) -> dict[str, Any] | None:
    path = root / "run/boot/boot-export.json"
    boot = _read(path)
    if boot is None:
        if ledger["run_started"]:
            receipt = _read(root / "run/receipt.json")
            not_started = (receipt is not None and isinstance(receipt.get("legs"), dict)
                           and receipt["legs"].get("exported_artifact_boot") == "not_run"
                           and not _safe(root / "run/boot", directory=True))
            if not not_started:
                errors.append("boot_evidence_missing")
        return None
    _require(ledger["run_started"] and _match(HEX32, boot.get("owner")) and boot.get("source_sha") == ledger["source"],
             "invalid_boot_state")
    resources = boot.get("resources")
    _require(isinstance(resources, dict) and set(resources) <= {"names", "container_id", "network_id", "image_id"},
             "invalid_boot_state")
    prefix = "mozaiks-reading-list-boot-" + boot["owner"]
    _require(resources.get("names") == {"container": prefix, "network": prefix,
                                      "image": "mozaiks-reading-list-boot:" + boot["owner"]}, "invalid_boot_state")
    for kind, pattern in (("container", CID), ("network", CID), ("image", IMAGE)):
        if kind + "_id" in resources:
            _require(_match(pattern, resources[kind + "_id"]), "invalid_boot_state")
    cleanup_state = boot.get("cleanup")
    _require(isinstance(cleanup_state, dict), "invalid_boot_state")
    pending = cleanup_state.get("pending_mutations")
    _require(isinstance(pending, list) and all(isinstance(item, str) and 0 < len(item) <= 80 for item in pending)
             and len(pending) <= 32 and len(set(pending)) == len(pending), "invalid_boot_state")
    return boot


def cleanup(root: Path, docker: Docker) -> dict[str, Any]:
    """Return an allowlisted proof; never adopt resource identities from names."""
    result: dict[str, Any] = {"verified": False, "errors": [], "pending_mutations": 0, "checked_resources": 0}
    errors = result["errors"]
    try:
        root = Path(os.path.abspath(root))
        _require(_safe(root, directory=True), "unsafe_path")
        ledger = _read(root / "ledger.json")
        _require(ledger is not None, "invalid_ledger")
        _ledger(ledger)
        run_id, parents, parent_images = _community(root, ledger, errors)
        boot = _boot(root, ledger, errors)
    except _Refusal as error:
        errors.append(str(error))
        return result
    except (OSError, ValueError, TypeError):
        errors.append("evidence_read_failed")
        return result
    preview = ledger.get("preview")
    result["pending_mutations"] = int(bool(preview and preview["pending"]))
    if boot:
        result["pending_mutations"] += len(boot["cleanup"]["pending_mutations"])
    if ledger["run_started"] and not ledger["child_settled"]:
        result["pending_mutations"] += 1
        errors.append("child_unsettled")
        return result
    mutable = result["pending_mutations"] == 0
    if not mutable:
        errors.append("pending_mutations")

    def mutate(*args: str) -> str:
        _require(result["pending_mutations"] == 0, "pending_mutations")
        try:
            return docker(*args)
        except Exception:
            # A lost CLI outcome does not prove that the daemon refused it.
            result["pending_mutations"] += 1
            raise

    checked_images: set[str] = set()

    def image_cleanup(name: str, image_id: str | None, labels: dict[str, str], *, remove: bool = True) -> None:
        by_name = _inspect(docker, "image", name)
        info = _inspect(docker, "image", image_id) if image_id else None
        if image_id is None:
            _require(by_name is None, "unregistered_resource")
        elif info is None:
            _require(by_name is None, "resource_identity")
        else:
            _owned(info, "image", image_id, labels)
            _require(by_name is not None and by_name.get("Id") == image_id, "resource_identity")
            _require(info.get("RepoTags") == [name] and not info.get("RepoDigests"), "image_references_changed")
        if name not in checked_images:
            result["checked_resources"] += 1
            checked_images.add(name)
        if info is not None and mutable and remove:
            mutate("image", "rm", image_id)
            _require(_inspect(docker, "image", image_id) is None and _inspect(docker, "image", name) is None,
                     "resource_remains")

    parent_info: dict[str, dict[str, Any] | None] = {}
    parent_names = {cid: f"{run_id}-{kind}" for kind, cid in parents.items()}
    parent_pins = {cid: parent_images[kind] for kind, cid in parents.items()}
    parent_ok = "boot_evidence_missing" not in errors
    for kind, cid in parents.items():
        try:
            info = _inspect(docker, "container", cid)
            by_name = _inspect(docker, "container", parent_names[cid])
            _require((info is None and by_name is None) or (info is not None and by_name is not None
                     and by_name.get("Id") == cid), "resource_identity")
            if info is not None:
                _owned(info, "container", cid, {PARENT_LABEL: run_id}, f"{run_id}-{kind}")
                _require(info.get("Image") == parent_images[kind], "resource_identity")
            result["checked_resources"] += 1
            parent_info[cid] = info
        except Exception:
            parent_ok = False
            errors.append("parent_identity")

    if boot and parent_ok and set(parents) == {"mongo", "identity"}:
        try:
            resources = boot["resources"]
            names = resources["names"]
            labels = {BOOT_LABEL: boot["owner"], SOURCE_LABEL: ledger["source"]}
            image_cleanup(names["image"], resources.get("image_id"), labels, remove=False)
            inspected = {}
            for kind in ("container", "network"):
                identity = resources.get(kind + "_id")
                by_name = _inspect(docker, kind, names[kind])
                info = _inspect(docker, kind, identity) if identity else None
                if identity is None:
                    _require(by_name is None, "unregistered_resource")
                elif info is None:
                    _require(by_name is None, "resource_identity")
                else:
                    _owned(info, kind, identity, labels, names[kind])
                    _require(by_name is not None and by_name.get("Id") == identity, "resource_identity")
                inspected[kind] = info
                result["checked_resources"] += 1
            container, network = inspected["container"], inspected["network"]
            cid, nid = resources.get("container_id"), resources.get("network_id")
            if container is not None:
                _require(container.get("Image") == resources.get("image_id"), "resource_identity")
                attached = container.get("NetworkSettings", {}).get("Networks")
                _require(isinstance(attached, dict) and set(attached) == {names["network"]}
                         and attached[names["network"]].get("NetworkID") == nid, "boot_network_identity")
            if network is not None:
                endpoints = network.get("Containers")
                _require(network.get("Internal") is True and network.get("Driver") == "bridge"
                         and isinstance(endpoints, dict), "boot_network_identity")
                _require(set(endpoints) <= {*parents.values(), *([cid] if cid else [])}, "boot_network_endpoints")
                for parent in parents.values():
                    info = parent_info[parent]
                    if parent in endpoints:
                        _require(info is not None and info.get("NetworkSettings", {}).get("Networks", {})
                                 .get(names["network"], {}).get("NetworkID") == nid, "boot_network_endpoints")
            if mutable:
                if container is not None:
                    mutate("rm", "--force", cid)
                    _require(_inspect(docker, "container", cid) is None, "resource_remains")
                if network is not None:
                    for parent, info in parent_info.items():
                        attached = info.get("NetworkSettings", {}).get("Networks", {}).get(names["network"]) if info else None
                        if attached is not None:
                            _require(attached.get("NetworkID") == nid, "boot_network_identity")
                            current = _inspect(docker, "container", parent)
                            _require(current is not None, "resource_identity")
                            _owned(current, "container", parent, {PARENT_LABEL: run_id}, parent_names[parent])
                            _require(current.get("Image") == parent_pins[parent]
                                     and current.get("NetworkSettings", {}).get("Networks", {})
                                     .get(names["network"], {}).get("NetworkID") == nid, "boot_network_identity")
                            mutate("network", "disconnect", nid, parent)
                            current = _inspect(docker, "container", parent)
                            _require(current is not None, "resource_identity")
                            _owned(current, "container", parent, {PARENT_LABEL: run_id})
                            _require(names["network"] not in current.get("NetworkSettings", {}).get("Networks", {}),
                                     "resource_remains")
                    current = _inspect(docker, "network", nid)
                    _require(current is not None, "resource_identity")
                    _owned(current, "network", nid, labels, names["network"])
                    _require(current.get("Containers") == {}, "boot_network_endpoints")
                    mutate("network", "rm", nid)
                    _require(_inspect(docker, "network", nid) is None, "resource_remains")
            image_cleanup(names["image"], resources.get("image_id"), labels)
        except Exception:
            parent_ok = False
            errors.append("boot_cleanup_unverified")
    elif boot:
        parent_ok = False
        errors.append("boot_parent_inventory_unverified")

    if mutable and parent_ok:
        for cid, info in parent_info.items():
            if info is None:
                continue
            try:
                current = _inspect(docker, "container", cid)
                _require(current is not None, "resource_identity")
                _owned(current, "container", cid, {PARENT_LABEL: run_id}, parent_names[cid])
                _require(current.get("Image") == parent_pins[cid], "resource_identity")
                mutate("rm", "--force", "--volumes", cid)
                _require(_inspect(docker, "container", cid) is None, "resource_remains")
            except Exception:
                errors.append("parent_cleanup_unverified")
    if preview is not None:
        try:
            image_cleanup(preview["name"], preview.get("id"), {HOST_LABEL: ledger["owner"], SOURCE_LABEL: ledger["source"]})
        except Exception:
            errors.append("preview_cleanup_unverified")
    result["errors"] = list(dict.fromkeys(errors))
    result["verified"] = not result["errors"] and result["pending_mutations"] == 0
    return result
