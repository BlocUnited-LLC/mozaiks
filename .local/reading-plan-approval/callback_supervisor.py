"""Pass the verified registration and synthetic identity to the isolated browser."""
import json
from urllib.parse import urlsplit

from browser_namespace import browser_command
from isolated_preview import ID, LABEL

RECEIPT_FIELDS = ("appId", "artifactId", "buildRegistryId", "version", "archiveSha256", "ownerSubject")
DRAFT_FIELDS = RECEIPT_FIELDS[:-1]


def callback_input(*, receipt, active_preview, actor, issuer):
    parsed = urlsplit(issuer)
    if (parsed.scheme, parsed.netloc, parsed.path) != ("http", "127.0.0.1:18182", "/realms/native-fixture"):
        raise ValueError("unexpected disposable issuer")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("unexpected disposable issuer fields")
    expected = {key: receipt[key] for key in DRAFT_FIELDS}
    if any(not value or active_preview.get(key) != value for key, value in expected.items()):
        raise ValueError("active preview differs from the persisted fixture receipt")
    if not ID.fullmatch(receipt["archiveSha256"]) or type(receipt["version"]) is not int or receipt["version"] < 1:
        raise ValueError("invalid fixture draft version")
    if not receipt["ownerSubject"] or actor["subject"] != receipt["ownerSubject"]:
        raise ValueError("fixture owner mismatch")
    if not actor["username"].startswith("fixture-") or not actor["password"]:
        raise ValueError("disposable identity required")
    return json.dumps({
        "receipt": {key: receipt[key] for key in RECEIPT_FIELDS},
        "activePreview": expected,
        "actor": {key: actor[key] for key in ("username", "password", "subject")},
        "issuer": issuer,
    }, separators=(",", ":"))


def run_callback(docker, *, receipt, active_preview, actor, issuer, **inventory):
    """Use the host owner's bounded Docker command runner, never a mounted socket."""
    data = callback_input(receipt=receipt, active_preview=active_preview, actor=actor, issuer=issuer)
    command = browser_command(**inventory)
    name = inventory["job"] + "-browser"
    try:
        result = docker(command[1:], timeout=20)
        container_id = result.stdout.strip()
        if not ID.fullmatch(container_id):
            raise RuntimeError("invalid callback container ID")
        outcome = docker(["start", "-ai", container_id], input=data, timeout=90)
        rows = [json.loads(line) for line in outcome.stdout.splitlines() if line.startswith("{")]
        if not any(row.get("signedCallback") is True and row.get("ownerRead") is True for row in rows):
            raise RuntimeError("missing exact signed callback receipt")
    finally:
        probe = docker(["container", "ls", "-aq", "--no-trunc", "--filter", f"name=^/{name}$"],
                       timeout=10)
        if found := probe.stdout.strip():
            row, = json.loads(docker(["container", "inspect", found], timeout=10).stdout)
            if (not ID.fullmatch(found) or row["Id"] != found
                    or row["Config"]["Labels"].get(LABEL) != inventory["job"]):
                raise RuntimeError("callback container ownership mismatch")
            docker(["rm", "-f", found], timeout=15)
            if docker(["container", "ls", "-aq", "--no-trunc", "--filter", f"id={found}"],
                      timeout=10).stdout.strip():
                raise RuntimeError("callback container cleanup unconfirmed")
