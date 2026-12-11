"""Construct the browser fixture launch from the host supervisor's Docker inventory."""
from ipaddress import IPv4Interface

from isolated_preview import GATEWAY, ID, JOB, LABEL

PREVIEW_ORIGIN = "http://127.0.0.1:3000"


def browser_command(*, job, network, preview, identity, image, browser_image):
    if not JOB.fullmatch(job):
        raise ValueError("invalid browser fixture job")
    network_id, preview_id, identity_id = network["Id"], preview["Id"], identity["Id"]
    image_id = image["Id"]
    if not all(ID.fullmatch(value) for value in (network_id, preview_id, identity_id)):
        raise ValueError("invalid fixture Docker identity")
    if (not image_id.startswith("sha256:") or not ID.fullmatch(image_id[7:])
            or image_id != browser_image or image["Config"].get("Volumes")):
        raise ValueError("browser requires the pinned mount-free fixture image")
    if (network["Name"] != job or network["Labels"].get(LABEL) != job
            or network["Driver"] != "bridge" or not network["Internal"] or network["EnableIPv6"]
            or network["Options"].get(GATEWAY) != "isolated"):
        raise ValueError("browser preview network is not fixture-owned and isolated")
    if preview_id == identity_id:
        raise ValueError("preview and identity must be separate containers")
    for container in (preview, identity):
        mounts = container.get("Mounts") or []
        realm_only = container is identity and len(mounts) == 1 and (
            mounts[0].get("Type") == "bind" and mounts[0].get("RW") is False
            and mounts[0].get("Destination") == "/opt/keycloak/data/import/realm.json"
        )
        if (container["Config"]["Labels"].get(LABEL) != job or not container["State"]["Running"]
                or set(container["NetworkSettings"]["Networks"]) != {job}
                or container["NetworkSettings"]["Networks"][job]["NetworkID"] != network_id
                or (mounts and not realm_only) or container["HostConfig"].get("Privileged")
                or container["HostConfig"].get("PortBindings")):
            raise ValueError("browser peer does not satisfy the isolated fixture contract")
    address = IPv4Interface(identity["NetworkSettings"]["Networks"][job]["IPAddress"]).ip
    return [
        "docker", "create", "-i", "--name", job + "-browser", "--label", f"{LABEL}={job}",
        "--pull=never", "--network", f"container:{preview_id}", "--read-only",
        "--user", "65534:65534", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--pids-limit=256", "--memory=1g", "--shm-size=256m", "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=128m,mode=1777", "-e", "HOME=/tmp",
        "-e", f"READING_PREVIEW_ORIGIN={PREVIEW_ORIGIN}",
        "-e", f"READING_BROWSER_RESOLVER=MAP identity {address}, EXCLUDE localhost, EXCLUDE 127.0.0.1, MAP * ~NOTFOUND",
        image_id, "node", "/opt/mozaiks-fixture/reading-plan-callback.mjs",
    ]
