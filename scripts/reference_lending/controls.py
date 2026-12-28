"""Operator-side read-only verification for the single #1198 worker.

No Azure identity or management tool belongs on the generated-app worker.
Use a trusted operator shell and the approved, independently reviewed runbook
digest. These readbacks cannot prove controller permission or actual deletion.
They never create, modify, dispatch, grant or release an allowance.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID


def check(ok: bool, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def instant(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    check(stamp.utcoffset() is not None, "Time zone required")
    return stamp.astimezone(UTC)


def read_arm(resource: str, version: str) -> bytes:
    # No subscription switch, shell, secret flags, body logging or write verbs.
    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / "arm"
        subprocess.run([
            "az", "rest", "--method", "get", "--url",
            "https://management.azure.com" + resource + "?api-version=" + version,
            "--only-show-errors", "--output-file", str(destination),
        ], check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return destination.read_bytes()


def schedules(*, group: str, run: str, started: str, automation: str, link: str,
              digest: str, read=read_arm, now=None) -> dict:
    """Check exact ARM readbacks against operator pins. T0 is the resource-group creation time."""
    check(re.fullmatch(r"[a-f0-9]{32}", run) and re.fullmatch(r"[a-f0-9]{64}", digest), "Invalid pins")
    prefix = r"/subscriptions/([a-f0-9-]{36})/resourceGroups/"
    match = re.fullmatch(prefix + "mz-lending-" + run, group)
    check(bool(match) and str(UUID(match[1])) == match[1] and str(UUID(link)) == link, "Unexpected worker scope")
    check(re.fullmatch(prefix + r"[a-zA-Z0-9_.-]+/providers/Microsoft.Automation/automationAccounts/[a-zA-Z0-9-]+",
                       automation) and automation.split("/")[2] == match[1]
          and not automation.lower().startswith(group.lower() + "/"), "Independent controller required")
    t0 = instant(started)

    def current():
        return now if now is not None else datetime.now(UTC)

    check(t0 <= current() < t0 + timedelta(hours=8), "Worker window expired")

    def get(resource, version="2024-10-23"):
        value = json.loads(read(resource, version))
        check(value["id"].lower() == resource.lower(), "Unexpected Azure resource")
        return value

    # The account must live outside the group that the one-shot job will delete.
    rg = get(group, "2024-03-01")
    check(rg["tags"]["lending-run"] == run and rg["properties"]["provisioningState"] == "Succeeded",
          "Worker ownership unverified")
    account = get(automation, "2023-11-01")
    check(account["properties"]["state"] == "Ok", "Automation account unavailable")
    identity = account["identity"]
    check(identity["type"] == "SystemAssigned" and UUID(identity["principalId"]).int != 0,
          "Dedicated system identity required")
    job = get(automation + "/jobSchedules/" + link)["properties"]
    name = "remove-lending-" + run
    check(job["jobScheduleId"] == link and job["schedule"]["name"] == name
          and job["runbook"]["name"] == name and not job.get("runOn") and not job.get("parameters"),
          "Expected a parameter-free linked cloud job")
    sched = get(automation + "/schedules/" + name)["properties"]
    delete = instant(sched["nextRun"])
    # Azure deletion is asynchronous. Leave at least one hour to verify absence.
    deadline = t0 + timedelta(hours=12)
    check(sched["isEnabled"] is True and sched["frequency"] == "OneTime"
          and delete == instant(sched["startTime"])
          and t0 + timedelta(hours=10) <= delete <= deadline - timedelta(hours=1),
          "Deletion must be scheduled between hours 10 and 11 from group creation")
    runbook = automation + "/runbooks/" + name
    check(get(runbook)["properties"]["state"] == "Published", "Unpublished cleanup")
    check(hashlib.sha256(read(runbook + "/content", "2024-10-23")).hexdigest() == digest,
          "Published cleanup bytes differ from independent review")
    vm_id = group + "/providers/Microsoft.Compute/virtualMachines/lending"
    vm = get(vm_id, "2024-07-01")
    props = vm["properties"]
    disk = props["storageProfile"]["osDisk"]
    check(props["provisioningState"] == "Succeeded" and vm["tags"]["lending-run"] == run and vm["location"] == "eastus"
          and props["hardwareProfile"]["vmSize"] == "Standard_D4s_v3"
          and disk["diskSizeGB"] == 128 and disk["managedDisk"]["storageAccountType"] == "StandardSSD_LRS"
          and disk["osType"] == "Linux" and not props["storageProfile"].get("dataDisks")
          and not vm.get("identity") and t0 <= instant(props["timeCreated"]) <= current(), "Unexpected worker")
    shutdown_id = group + "/providers/Microsoft.DevTestLab/schedules/shutdown-computevm-lending"
    shutdown = get(shutdown_id, "2018-09-15")["properties"]
    check(shutdown["provisioningState"] == "Succeeded" and not shutdown.get("weeklyRecurrence")
          and not shutdown.get("hourlyRecurrence"), "Inactive or ambiguous VM shutdown schedule")
    hhmm = shutdown["dailyRecurrence"]["time"]
    check(re.fullmatch("[0-9]{4}", hhmm) and shutdown["status"] == "Enabled"
          and shutdown["timeZoneId"] == "UTC" and shutdown["targetResourceId"].lower() == vm_id.lower()
          and shutdown["taskType"] == "ComputeVmShutdownTask", "VM shutdown target not verified")
    stop = t0.replace(hour=int(hhmm[:2]), minute=int(hhmm[2:]), second=0, microsecond=0)
    if stop <= t0:
        stop += timedelta(days=1)
    guest_halt = t0 + timedelta(hours=7)
    check(stop <= t0 + timedelta(hours=8) and current() + timedelta(minutes=90 + 30 + 20) <= min(stop, guest_halt),
          "Insufficient time before guest halt or invalid deallocation time")
    return {"evidence": "schedule_readback_only", "deallocate_by_utc": stop.isoformat(),
            "delete_scheduled_utc": delete.isoformat(), "delete_by_utc": deadline.isoformat(),
            "controller_sha256": digest,
            "admitted": False, "deleted": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("group", "run", "started", "automation", "link", "digest"):
        parser.add_argument("--" + field, required=True)
    options = vars(parser.parse_args())
    try:
        print(json.dumps(schedules(**options), sort_keys=True))
    except (KeyError, TypeError, ValueError, AttributeError, OSError, subprocess.SubprocessError):
        raise SystemExit("Worker control evidence missing or mismatched. No admission.") from None
