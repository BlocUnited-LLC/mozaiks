"""Own the disposable Ubuntu issuer, stores, and callback run."""
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
from time import monotonic, sleep
from pathlib import Path
from uuid import uuid4

from boot_callback import private_write
from isolated_preview import GATEWAY, ID, LABEL
from issuer_relay import ORIGIN
from keycloak_fixture import keycloak_command
from launch_callback import docker, require_public_job

ROOT = Path(__file__).resolve().parent
SEED = ".local/reading-plan-approval/test_reading_plan_approval.py::test_reading_list_reaches_reviewed_design[True]"


def realm_payload(owner, secret):
    baseline = json.loads(Path("examples/canonical-apps/community/tests/identity-realm.json").read_text(encoding="utf-8"))
    scopes = [scope for scope in baseline["clientScopes"] if scope["name"] in {"basic", "profile", "email"}]
    profile = next(scope for scope in scopes if scope["name"] == "profile")
    profile["protocolMappers"].append({"name": "fixture reader", "protocol": "openid-connect",
        "protocolMapper": "oidc-hardcoded-claim-mapper", "config": {"claim.name": "roles",
            "claim.value": "reader", "jsonType.label": "String", "access.token.claim": "true"}})
    return {
        "clientScopes": scopes, "defaultDefaultClientScopes": ["basic", "profile", "email"],
        "realm": "native-fixture", "enabled": True, "sslRequired": "none",
        "attributes": {"frontendUrl": ORIGIN},
        "clients": [{"clientId": "fixture-registrar", "protocol": "openid-connect",
                     "enabled": True, "secret": secret, "serviceAccountsEnabled": True,
                     "publicClient": False, "standardFlowEnabled": False, "directAccessGrantsEnabled": False}],
        "users": [
            {"id": owner["subject"], "username": owner["username"], "enabled": True,
             "email": owner["email"], "emailVerified": True, "firstName": "Fixture", "lastName": "Owner",
             "credentials": [{"type": "password", "value": owner["password"], "temporary": False}]},
            {"username": "service-account-fixture-registrar", "enabled": True,
             "serviceAccountClientId": "fixture-registrar",
             "clientRoles": {"realm-management": ["manage-clients"]}},
        ],
    }


def run_owned(root, *, preview_image, browser_image, keycloak_image, mongo_image, runner=docker, python=None):
    images = (preview_image, browser_image, keycloak_image, mongo_image)
    if any(not image.startswith("sha256:") or not ID.fullmatch(image[7:]) for image in images):
        raise ValueError("fixture job only accepts immutable local images")
    job = "reading-net-" + uuid4().hex
    label = f"{LABEL}={job}"
    owner = {"username": "fixture-owner-" + uuid4().hex[:10], "password": secrets.token_urlsafe(24),
             "subject": str(uuid4())}
    owner["email"] = owner["username"] + "@example.test"
    registrar_secret = secrets.token_urlsafe(32)
    owned = []
    network = None

    def command(*args, timeout=15):
        return runner(list(args), timeout=timeout).stdout.strip()

    def create(args):
        identity = command(*args)
        if not ID.fullmatch(identity):
            raise RuntimeError("fixture allocation returned an invalid ID")
        owned.append(identity)
        command("start", identity)
        return identity

    try:
        network = command("network", "create", "--internal", "--driver", "bridge", "--opt",
                          f"{GATEWAY}=isolated", "--label", label, job)
        if not ID.fullmatch(network):
            raise RuntimeError("fixture network ID invalid")
        info, = json.loads(command("network", "inspect", network))
        if (not info["Internal"] or info["EnableIPv6"] or info["Options"].get(GATEWAY) != "isolated"
                or info["Labels"].get(LABEL) != job or info["Id"] != network):
            raise RuntimeError("fixture network boundary rejected")
        private_write(root, "realm.json", realm_payload(owner, registrar_secret))
        # The image user can read only this synthetic import through its read-only mount.
        (root / "realm.json").chmod(0o644)
        keycloak = create(keycloak_command(job=job, network_id=network, image_id=keycloak_image,
            private_realm_path=str(root / "realm.json"))[1:])
        peer = create(["create", "--name", job + "-db", "--label", label, "--pull=never",
                       "--network", network, "--dns", "127.0.0.1", "--cap-drop=ALL",
                       "--tmpfs", "/data/db:rw,nosuid,nodev,size=512m", mongo_image,
                       "mongod", "--bind_ip_all", "--quiet"])
        host_db = create(["create", "--name", job + "-store", "--label", label, "--pull=never",
                          "--publish", "127.0.0.1:27028:27017", "--tmpfs",
                          "/data/db:rw,nosuid,nodev,size=512m", mongo_image, "mongod", "--bind_ip_all", "--quiet"])
        for identity, probe in (
            (keycloak, ["bash", "-c", "exec 3<>/dev/tcp/127.0.0.1/8080"]),
            (peer, ["mongosh", "--quiet", "--eval", "if (db.adminCommand({ping:1}).ok !== 1) quit(1)"]),
            (host_db, ["mongosh", "--quiet", "--eval", "if (db.adminCommand({ping:1}).ok !== 1) quit(1)"]),
        ):
            deadline = monotonic() + 30
            while True:
                try:
                    command("exec", identity, *probe, timeout=4)
                    break
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                    if monotonic() >= deadline:
                        raise RuntimeError("fixture service readiness failed") from None
                    sleep(0.5)
        if host_db == peer:
            raise RuntimeError("fixture stores must be separate")
        private_write(root, "reading-owned-inventory.json", {"job": job, "networkId": network,
            "identityId": keycloak, "dbId": peer, "browserImage": browser_image, "previewImage": preview_image})
        private_write(root, "reading-synthetic-owner.json", owner)
        private_write(root, "owner-session.json", {"origin": "http://127.0.0.1:8187", "subject": owner["subject"]})
        private_write(root, "private-identities.json", [{"email": owner["email"]}])

        environment = {key: os.environ[key] for key in (
            "PATH", "HOME", "GITHUB_ACTIONS", "GITHUB_REPOSITORY", "GITHUB_REF", "GITHUB_EVENT_NAME",
            "GITHUB_RUN_ATTEMPT", "RUNNER_OS", "RUNNER_ENVIRONMENT", "RUNNER_TEMP", "MONGO_URI",
        ) if key in os.environ}
        environment.update(
            PYTHON_DOTENV_DISABLED="1", PYTHONPATH=os.pathsep.join(
                (str(Path.cwd()), ".local/reading-list-mongo", ".local/reading-pair-portable")),
            ENV="development", AUTH_ENABLED="true", AUTH_PROVIDER="keycloak",
            KEYCLOAK_URL=ORIGIN, KEYCLOAK_REALM="native-fixture", KEYCLOAK_CLIENT_ID="native-studio",
            MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_ID="fixture-registrar",
            MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_SECRET=registrar_secret,
            MOZAIKS_LLM_CONFIG_SKIP_MONGO="1", MOZAIKS_CHECK_READING_LIST_PREVIEW_ADMISSION="1",
            MOZAIKS_GENERATED_ARTIFACTS_PATH=str(root / "generated"),
            MOZAIKS_READING_LIST_DISPOSABLE_OWNER_HANDOFF=str(root / "owner-session.json"),
        )

        def invoke(args, timeout):
            result = subprocess.run([sys.executable, "-B", *args], env=environment,
                                    text=True, capture_output=True, timeout=timeout)
            if result.returncode:
                safe = [row for row in (result.stdout + result.stderr).splitlines()
                        if row.startswith(("reading_plan_fixture_boot=", "reading_plan_callback_launch="))]
                print("\n".join(safe), flush=True)
                raise RuntimeError("fixture subprocess failed")

        call = python or invoke
        call(["-m", "pytest", "-q", "-s", "-o", "addopts=", "-p", "no:cacheprovider",
              "--basetemp", str(root / "seed"), SEED], 95)
        call([str(ROOT / "boot_callback.py"), str(root)], 210)
        print("reading_plan_fixture_callback=passed", flush=True)
    finally:
        # Inspect every name recovered under the exact job label before removing it.
        failures = []
        found = command("ps", "-aq", "--no-trunc", "--filter", f"label={label}").splitlines()
        for item in dict.fromkeys(reversed([*owned, *found])):
            if item not in found:
                continue
            try:
                if not ID.fullmatch(item):
                    raise ValueError("invalid cleanup ID")
                row, = json.loads(command("container", "inspect", item))
                if row["Id"] != item or row["Config"]["Labels"].get(LABEL) != job:
                    raise ValueError("cleanup identity mismatch")
                command("rm", "-fv", item)
            except Exception:
                failures.append("container")
        if network and ID.fullmatch(network):
            try:
                row, = json.loads(command("network", "inspect", network))
                if row["Id"] != network or row["Labels"].get(LABEL) != job:
                    raise ValueError("network cleanup identity mismatch")
                command("network", "rm", network)
            except Exception:
                failures.append("network")
        if failures or command("ps", "-aq", "--filter", f"label={label}") or command(
                "network", "ls", "-q", "--filter", f"label={label}"):
            raise RuntimeError("fixture resource teardown unconfirmed")
        print("reading_plan_fixture_owned_cleanup=passed", flush=True)


if __name__ == "__main__":
    def terminate(*_):
        raise SystemExit(124)

    signal.signal(signal.SIGTERM, terminate)
    try:
        require_public_job(os.environ, sys.platform)
        os.umask(0o077)
        with tempfile.TemporaryDirectory(prefix="reading-approval-", dir=os.environ["RUNNER_TEMP"]) as temporary:
            run_owned(Path(temporary), preview_image=os.environ["READING_PREVIEW_IMAGE"],
                      browser_image=os.environ["READING_BROWSER_IMAGE"],
                      keycloak_image=os.environ["READING_KEYCLOAK_IMAGE"], mongo_image=os.environ["READING_MONGO_IMAGE"])
    except Exception as error:
        print(f"reading_plan_fixture_job=failed category={type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
