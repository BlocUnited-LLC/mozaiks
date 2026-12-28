"""Fail closed on stale, detached, wrong-scope and expired Azure control metadata."""

import json
from hashlib import sha256

import pytest

from scripts.reference_lending import controls

RUN = "1" * 32
ROOT = "/subscriptions/11111111-2222-3333-4444-555555555555/resourceGroups/"
GROUP = ROOT + "mz-lending-" + RUN
ACCOUNT = ROOT + "disposable-controls/providers/Microsoft.Automation/automationAccounts/control"
JOB = "11111111-2222-3333-4444-555555555556"
NAME = "remove-lending-" + RUN
VM = GROUP + "/providers/Microsoft.Compute/virtualMachines/lending"
DELETE = "2026-12-29T08:15:30Z"


def receipt(case, *, delete=DELETE):
    options = dict(group=GROUP, run=RUN, started="2026-12-28T22:15:30Z", automation=ACCOUNT, link=JOB,
                   digest=sha256(b"independently reviewed bytes").hexdigest(),
                   now=controls.instant("2026-12-28T23:10:00Z"))
    if case == "shared":
        options["automation"] = ACCOUNT.replace(ROOT + "disposable-controls", GROUP)
    if case == "late":
        options["now"] = controls.instant("2026-12-29T05:00:00Z")
    if case == "guestCutoff":
        options["now"] = controls.instant("2026-12-29T03:00:00Z")
    if case == "path":
        options["group"] += "/../other"
    resources = {
        GROUP: {"provisioningState": "Succeeded"},
        ACCOUNT: {"state": "Suspended" if case == "suspended" else "Ok"},
        ACCOUNT + "/jobSchedules/" + JOB: {
            "jobScheduleId": JOB, "schedule": {"name": NAME if case != "unlinked" else "other"},
            "runbook": {"name": NAME}, "parameters": {"target": "other"} if case == "parameter" else {},
            "runOn": "worker" if case == "hybrid" else "",
        },
        ACCOUNT + "/schedules/" + NAME: {
            "frequency": "Day" if case == "repeat" else "OneTime", "isEnabled": case != "disabled",
            "startTime": delete, "nextRun": "2026-12-29T08:16:00Z" if case == "mismatch" else delete,
        },
        ACCOUNT + "/runbooks/" + NAME: {"state": "Edit" if case == "draft" else "Published"},
        VM: {
            "provisioningState": "Failed" if case == "vmFailed" else "Succeeded",
            "timeCreated": "2026-12-28T22:20:00Z",
            "hardwareProfile": {"vmSize": "Standard_D4s_v3"},
            "storageProfile": {"osDisk": {"diskSizeGB": 256 if case == "disk" else 128, "osType": "Linux",
                                          "managedDisk": {"storageAccountType": "StandardSSD_LRS"}}},
        },
        GROUP + "/providers/Microsoft.DevTestLab/schedules/shutdown-computevm-lending": {
            "provisioningState": "Failed" if case == "shutdownFailed" else "Succeeded",
            "weeklyRecurrence": {"time": "0615"} if case == "ambiguous" else None,
            "dailyRecurrence": {"time": "0616" if case == "over8" else "0615"}, "timeZoneId": "UTC",
            "taskType": "ComputeVmShutdownTask", "status": "Enabled",
            "targetResourceId": VM + "-other" if case == "wrongVm" else VM,
        },
    }

    def read(resource, version):
        if resource == ACCOUNT + "/runbooks/" + NAME + "/content":
            return b"unexpected" if case == "drift" else b"independently reviewed bytes"
        row = dict(id=resource, properties=resources[resource], location="eastus",
                   tags={"lending-run": "other" if case == "reused" else RUN})
        if resource == ACCOUNT or case == "workerIdentity" and resource == VM:
            row["identity"] = {"type": "SystemAssigned", "principalId": JOB}
        return json.dumps(row).encode()

    return controls.schedules(**options, read=read)


def test_midnight_crossover_does_not_authorize_a_run():
    data = receipt("ok")
    assert data["deallocate_by_utc"] == "2026-12-29T06:15:00+00:00"
    assert data["delete_scheduled_utc"] == "2026-12-29T08:15:30+00:00"
    assert data["delete_by_utc"] == "2026-12-29T10:15:30+00:00"
    assert not data["admitted"] and not data["deleted"]


@pytest.mark.parametrize("case", ["shared", "late", "path", "unlinked", "parameter", "hybrid", "repeat", "disabled",
                                  "mismatch", "guestCutoff", "draft", "disk", "over8", "wrongVm", "drift", "reused", "workerIdentity",
                                  "vmFailed", "shutdownFailed", "ambiguous", "suspended"])
def test_mismatched_cleanup_blocks(case):
    with pytest.raises(ValueError):
        receipt(case)


def test_last_allowed_trigger_leaves_an_hour_to_verify_deletion():
    data = receipt("ok", delete="2026-12-29T09:15:30Z")
    assert data["delete_scheduled_utc"] == "2026-12-29T09:15:30+00:00"
    assert data["delete_by_utc"] == "2026-12-29T10:15:30+00:00"
    assert not data["admitted"] and not data["deleted"]


@pytest.mark.parametrize("delete", [
    "2026-12-29T08:15:29Z", "2026-12-29T09:15:31Z", "2026-12-29T10:15:30Z",
    "2026-12-29T10:15:31Z", "2026-12-29T22:14:00Z", "2026-12-30T00:00:00Z",
])
def test_even_matching_schedule_times_outside_cleanup_window_are_rejected(delete):
    with pytest.raises(ValueError, match="Deletion"):
        receipt("ok", delete=delete)


def test_az_reader_only_uses_get_and_preserves_raw_published_bytes(monkeypatch):
    from pathlib import Path

    def rest(command, **kwargs):
        assert command[:4] == ["az", "rest", "--method", "get"]
        assert command[5].startswith("https://management.azure.com" + ACCOUNT)
        assert kwargs["check"] and kwargs["timeout"] == 30
        Path(command[-1]).write_bytes(b"raw\r\nbytes")

    monkeypatch.setattr(controls.subprocess, "run", rest)
    assert controls.read_arm(ACCOUNT + "/runbooks/" + NAME + "/content", "2024-10-23") == b"raw\r\nbytes"
