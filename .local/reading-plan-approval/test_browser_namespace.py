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
    assert f"READING_PREVIEW_ORIGIN={PREVIEW_ORIGIN}" in command
    assert any("MAP identity 172.28.0.3" in arg for arg in command)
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
