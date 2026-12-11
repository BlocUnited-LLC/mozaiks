"""Canonical Keycloak launch arguments for the Ubuntu fixture supervisor."""
import re

from isolated_preview import ID, JOB, LABEL
from issuer_relay import ORIGIN


def keycloak_command(*, job, network_id, image_id, private_realm_path):
    if not JOB.fullmatch(job) or not ID.fullmatch(network_id) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("Keycloak requires an owned job and immutable Docker references")
    if not private_realm_path.startswith("/") or "," in private_realm_path:
        raise ValueError("Keycloak requires a bounded disposable import path")
    return ["docker", "create", "--name", f"{job}-identity", "--label", f"{LABEL}={job}",
            "--pull=never", "--network", network_id, "--dns", "127.0.0.1", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--pids-limit=384", "--memory=1g",
            "--mount", f"type=bind,src={private_realm_path},dst=/opt/keycloak/data/import/realm.json,readonly",
            image_id, "start-dev", "--import-realm", "--hostname", ORIGIN]
