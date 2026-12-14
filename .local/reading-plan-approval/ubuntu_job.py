"""Own the disposable Ubuntu issuer, stores, and callback run."""
import contextlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
from time import monotonic, sleep
from pathlib import Path
from uuid import uuid4

from boot_callback import private_write
from callback_supervisor import APPROVAL_RECEIPT, BOOKS_SHAPE_RECEIPT, BOOKS_VIEW_RECEIPT, PRIVACY_PHASE_PATTERN, READBACK_RECEIPT, RELOAD_RECEIPT, SEED_HTTP_PATTERN, SEED_PHASE_PATTERN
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


CALLBACK_STAGES = frozenset(
    "entry_imports|job_config|product_imports|registrar_config|handoff|artifact_resolve|preview_allocate|preview_sync|identity_inspect|issuer_stage|issuer_start|issuer_host_discovery|issuer_preview_discovery|model_stage|model_start|model_readiness|preview_start|launch_handoff|draft_readback|preview_egress|browser_callback|preview_teardown".split("|")
)


def safe_callback_receipts(output):
    for line in output.splitlines():
        if line.removeprefix("reading_plan_callback_stage=") in CALLBACK_STAGES and line.startswith(
            "reading_plan_callback_stage="
        ):
            yield line
        elif re.fullmatch(r"reading_plan_browser_phase=(browser_import|fixture_handoff|preview_http_preflight|credentialless_browser_start"
                          r"|preview_login|preview_navigation|preview_login_action|issuer_redirect|token_exchange|signed_callback|authorized_preview_read|browser_close|container_create"
                          r"|container_attach|container_cleanup|client_deregistration|preview_cleanup|v2_seed|v2_cancel|v2_confirm|v2_persistence_seed|v2_persistence_seed_writes|v2_persistence_display|v2_mongo_persistence_seed|v2_mongo_persistence_display|v2_mongo_persistence_display_after_error|v2_mongo_seed|v2_seed_books_inserted|v2_mongo_seed_after_error|v2_mongo_cancel|v2_mongo_confirm|v2_reader_sign_in|v2_owned_row|v2_select_radio|v2_workflow_button|v2_workflow_trigger|v2_workflow_socket|v2_approval_heading|v2_approval_proposal|v2_decision_click|v2_decision_settled|v2_approve_card_closed|v2_approve_terminal_reply|v2_reader_window|v2_reader_reclaim|v2_approve_own_session|v2_approve_own_readback|v2_reload_readback|v2_decline_terminal|v2_reload_books_ready|v2_reload_goto|v2_reload_document|v2_reload_auth|v2_reload_fetch|v2_mongo_decline_after_error|v2_mongo_confirm_after_error|v2_confirm_reader_a|v2_confirm_reader_b|v2_confirm_privacy|v2_persist_reader_a|v2_persist_reader_b) result=(failed|passed)", line):
            yield line
        elif re.fullmatch(r"reading_plan_(preview_navigation|v2_workflow_trigger|v2_reload_document|v2_reload_readback)_http=[1-5][0-9]{2}", line):
            yield line
        elif re.fullmatch(r"reading_plan_browser_error=v2_(reader_sign_in|owned_row|select_radio|workflow_button|workflow_trigger|workflow_socket|approval_heading|approval_proposal|decision_click|decision_settled|approve_card_closed|approve_terminal_reply|reader_window|approve_own_session|approve_own_readback|reload_readback|decline_terminal|reload_books_ready|reload_goto|reload_document|reload_auth|reload_fetch|confirm_reader_a|confirm_reader_b|confirm_privacy|persist_reader_a|persist_reader_b) category=(timeout|assertion|error|navigation-aborted|target-closed)", line):
            yield line
        elif re.fullmatch(rf"reading_plan_browser_phase={SEED_PHASE_PATTERN} result=(failed|passed)", line):
            yield line
        elif re.fullmatch(rf"reading_plan_browser_error={SEED_PHASE_PATTERN} category=(timeout|assertion|error)", line):
            yield line
        elif any(re.fullmatch(pattern, line) for pattern in (READBACK_RECEIPT, APPROVAL_RECEIPT, RELOAD_RECEIPT, BOOKS_VIEW_RECEIPT, BOOKS_SHAPE_RECEIPT)):
            yield line
        elif re.fullmatch(r"reading_plan_(?:v2_approve_own_readback_http=[1-5][0-9]{2}|v2_mongo_reader_[ab]_writes=(?:zero|one|unexpected))", line):
            yield line
        elif re.fullmatch(rf"reading_plan_{SEED_HTTP_PATTERN}_http=[1-5][0-9]{{2}}", line):
            yield line
        elif re.fullmatch(rf"reading_plan_browser_phase={PRIVACY_PHASE_PATTERN} result=(failed|passed)", line):
            yield line
        elif re.fullmatch(rf"reading_plan_browser_error={PRIVACY_PHASE_PATTERN} category=(timeout|assertion|error|navigation-aborted|target-closed)", line):
            yield line
        elif re.fullmatch(rf"reading_plan_{PRIVACY_PHASE_PATTERN}_http=[1-5][0-9]{{2}}", line):
            yield line
        elif re.fullmatch(r"reading_plan_v2_(?:model_requests=[0-9] admitted=[0-9]|persistence_relay_requests=0 admitted=0)", line):
            yield line
        elif re.fullmatch(r"reading_plan_(fixture_boot|callback_launch)=failed category="
                          r"(ValueError|RuntimeError|KeyError|TimeoutError|CalledProcessError|TimeoutExpired"
                          r"|ImportError|ModuleNotFoundError|IndexError|FileNotFoundError)", line):
            yield line

def report_failure(phase, error):
    if isinstance(error, subprocess.CalledProcessError):
        category = "command_exit"
        code = error.returncode
    elif isinstance(error, subprocess.TimeoutExpired):
        category, code = "command_timeout", None
    elif isinstance(error, SystemExit):
        category, code = "interrupted", None
    elif isinstance(error, ValueError):
        category, code = "contract_refused", None
    else:
        category, code = "runtime_failure", None
    status = f" exit={code}" if type(code) is int and -255 <= code <= 255 else ""
    print(f"reading_plan_fixture_phase={phase} result=failed class={category}{status}", flush=True)

def run_owned(root, *, preview_image, browser_image, keycloak_image, mongo_image, runner=docker, python=None, reader_v2=False, positive_only=False, persistence_only=False):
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
    phase = "network_allocate"
    failure = None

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
        realm = realm_payload(owner, registrar_secret)
        if ((positive_only or persistence_only) and not reader_v2) or (positive_only and persistence_only):
            raise ValueError("invalid reader-v2 mode selection")
        if reader_v2:
            if positive_only:
                private_write(root, "reading-v2-positive.json", {"positiveOnly": True})
            if persistence_only:
                private_write(root, "reading-v2-persistence.json", {"persistenceOnly": True})
            sys.path.insert(0, str(ROOT.with_name("reading-plan-approval-v2")))
            from fixture_v2 import reader_identities, realm_with_readers

            readers = reader_identities()
            realm = realm_with_readers(realm, readers)
            private_write(root, "reading-synthetic-readers.json", readers)
        private_write(root, "realm.json", realm)
        # The image user can read only this synthetic import through its read-only mount.
        (root / "realm.json").chmod(0o644)
        phase = "keycloak_allocate"
        keycloak = create(keycloak_command(job=job, network_id=network, image_id=keycloak_image,
            private_realm_path=str(root / "realm.json"))[1:])
        phase = "peer_mongo_allocate"
        peer = create(["create", "--name", job + "-db", "--label", label, "--pull=never",
                       "--network", network, "--dns", "127.0.0.1", "--cap-drop=ALL",
                       "--user", "999:999", "--security-opt", "no-new-privileges",
                       "--tmpfs", "/data/db:rw,nosuid,nodev,size=512m,uid=999,gid=999,mode=0700",
                       "--tmpfs", "/data/configdb:rw,nosuid,nodev,size=16m,uid=999,gid=999,mode=0700", mongo_image,
                       "mongod", "--bind_ip_all", "--quiet"])
        phase = "host_mongo_allocate"
        host_db = create(["create", "--name", job + "-store", "--label", label, "--pull=never",
                          "--publish", "127.0.0.1:27028:27017", "--tmpfs",
                          "/data/db:rw,nosuid,nodev,size=512m", mongo_image, "mongod", "--bind_ip_all", "--quiet"])
        for phase, identity, probe in (
            ("keycloak_readiness", keycloak, ["bash", "-c", "exec 3<>/dev/tcp/127.0.0.1/8080"]),
            ("peer_mongo_readiness", peer, ["mongosh", "--host", "127.0.0.1", "--port", "27017", "--quiet", "--eval", "if (db.adminCommand({ping:1}).ok !== 1) quit(1)"]),
            ("host_mongo_readiness", host_db, ["mongosh", "--host", "127.0.0.1", "--port", "27017", "--quiet", "--eval", "if (db.adminCommand({ping:1}).ok !== 1) quit(1)"]),
        ):
            deadline = monotonic() + 30
            while True:
                try:
                    command("exec", identity, *probe, timeout=4)
                    break
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                    if monotonic() >= deadline:
                        if phase == "peer_mongo_readiness":
                            with contextlib.suppress(Exception):
                                row, = json.loads(command("container", "inspect", identity))
                                if row["Id"] == identity and row["Config"]["Labels"].get(LABEL) == job:
                                    state = row["State"]
                                    running, exit_code = state["Running"], state["ExitCode"]
                                    if type(running) is bool and type(exit_code) is int and 0 <= exit_code <= 255:
                                        print(f"reading_plan_peer_mongo_running={str(running).lower()} exit={exit_code}",
                                              flush=True)
                        raise
                    sleep(0.5)
        phase = "private_handoff"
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
            for row in safe_callback_receipts(result.stdout + result.stderr):
                print(row, flush=True)
            if result.returncode:
                raise subprocess.CalledProcessError(result.returncode, "fixture_python")
        call = python or invoke
        phase = "draft_seed"
        call(["-m", "pytest", "-q", "-s", "-o", "addopts=", "-p", "no:cacheprovider",
              "--basetemp", str(root / "seed"), SEED.replace("[True]", "[reader-v2]") if reader_v2 else SEED], 95)
        phase = "callback_boot"
        call([str(ROOT / "boot_callback.py"), str(root)], 270 if reader_v2 else 210)
        receipt = "persistence_display" if persistence_only else "callback"
        print(f"reading_plan_fixture_{receipt}=passed", flush=True)
    except BaseException as error:
        failure = error
        report_failure(phase, error)
        raise
    finally:
        try:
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
        except Exception as error:
            report_failure("owned_cleanup", error)
            if failure is None:
                raise

if __name__ == "__main__":
    def terminate(*_):
        raise SystemExit(124)

    signal.signal(signal.SIGTERM, terminate)
    try:
        require_public_job(os.environ, sys.platform)
        if sys.argv[1:] not in ([], ["--reader-v2"], ["--reader-v2-positive"], ["--reader-v2-persistence"]):
            raise ValueError("unknown fixture mode")
        os.umask(0o077)
        with tempfile.TemporaryDirectory(prefix="reading-approval-", dir=os.environ["RUNNER_TEMP"]) as temporary:
            run_owned(Path(temporary), preview_image=os.environ["READING_PREVIEW_IMAGE"],
                      browser_image=os.environ["READING_BROWSER_IMAGE"],
                      keycloak_image=os.environ["READING_KEYCLOAK_IMAGE"], mongo_image=os.environ["READING_MONGO_IMAGE"], reader_v2=bool(sys.argv[1:]),
                      positive_only=(sys.argv[1:] == ["--reader-v2-positive"]),
                      persistence_only=(sys.argv[1:] == ["--reader-v2-persistence"]))
    except Exception as error:
        print(f"reading_plan_fixture_job=failed category={type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
