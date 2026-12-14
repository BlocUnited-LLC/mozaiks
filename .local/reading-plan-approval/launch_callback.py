"""GitHub-hosted Ubuntu entry point for the registered Reading Plan callback."""
import asyncio
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

from callback_supervisor import run_callback
from isolated_preview import ID, LABEL

EGRESS_CHECK = """
import socket
from pathlib import Path
assert all(row.split()[1] != '00000000' for row in Path('/proc/net/route').read_text().splitlines()[1:])
assert all(not (row.split()[1] == '00' and int(row.split()[8], 16) & 1)
           for row in Path('/proc/net/ipv6_route').read_text().splitlines())
try:
    socket.getaddrinfo('outside-reading-fixture.invalid', 443)
except socket.gaierror:
    pass
else:
    raise RuntimeError('external_dns_resolved')
with socket.create_connection(('127.0.0.1', 18763), timeout=2):
    pass
"""


def require_public_job(env, platform):
    expected = {
        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "BlocUnited-LLC/mozaiks",
        "GITHUB_REF": "refs/heads/test/factory-launcher-boundary",
        "GITHUB_EVENT_NAME": "push", "GITHUB_RUN_ATTEMPT": "1",
        "RUNNER_OS": "Linux", "RUNNER_ENVIRONMENT": "github-hosted",
        "MONGO_URI": "mongodb://127.0.0.1:27028/mozaiksai",
    }
    if platform != "linux" or any(env.get(key) != value for key, value in expected.items()):
        raise ValueError("callback requires the exact credentialless Ubuntu job")


def private_json(root, name):
    path = root / name
    if path.is_symlink() or not path.is_file() or stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise ValueError("expected a private fixture handoff file")
    return json.loads(path.read_text(encoding="utf-8"))


def verify_draft(receipt, record, rows, digest, workflow_version):
    expected = (receipt["appId"], receipt["artifactId"], receipt["version"], receipt["ownerSubject"])
    actual = (record.app_id, record.id, record.version_number, record.commit_metadata.author_user_id)
    if actual != expected or digest != receipt["archiveSha256"] or workflow_version != receipt["workflowArtifactId"]:
        raise ValueError("registered draft identity or digest mismatch")
    candidates = [
        row for row in rows if (
            row.get("app_id") == "mozaiks-factory" and row.get("target_app_id") == receipt["appId"] and row.get("artifact_id") == receipt["artifactId"]
            and row.get("build_registry_id") == receipt["buildRegistryId"]
            and row.get("user_id") == receipt["ownerSubject"] and row.get("provider") == "docker"
            and row.get("phase") == "active" and row.get("status") == "running"
        )
    ]
    if len(candidates) != 1 or not ID.fullmatch(candidates[0].get("session_id") or ""):
        raise ValueError("exact saved preview is not active")
    return candidates[0]


def docker(args, *, timeout, input=None):
    return subprocess.run(["docker", *args], input=input, text=True, capture_output=True,
                          env={key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ},
                          timeout=timeout, check=True)


def verify_namespace(*, receipt, preview_id, job, network_id, identity_id, image_id, runner=docker):
    from browser_namespace import browser_command

    def inspect(kind, identifier):
        row, = json.loads(runner([kind, "inspect", identifier], timeout=10).stdout)
        return row

    inventory = {"job": job, "network": inspect("network", network_id),
                 "preview": inspect("container", preview_id), "identity": inspect("container", identity_id),
                 "image": inspect("image", image_id), "browser_image": image_id}
    browser_command(**inventory)
    if inventory["preview"]["Config"]["Labels"].get(LABEL) != job:
        raise ValueError("preview ownership mismatch")
    host = inventory["preview"]["HostConfig"]
    if host.get("Dns") != ["127.0.0.1"] or host.get("NetworkMode") != network_id:
        raise ValueError("preview DNS or network mode differs from the isolated fixture")
    runner(["exec", preview_id, "python", "-IB", "-c", EGRESS_CHECK], timeout=10)
    active = {name: receipt[name] for name in ("appId", "artifactId", "version", "buildRegistryId", "archiveSha256")}
    return inventory, active


def v2_mongo_snapshot(root, *, docker, preview_id, app_id, readers, settled, diagnose=False):
    import sys

    sys.path.insert(0, str(Path(__file__).parent.with_name("reading-plan-approval-v2")))
    from durable_receipt import verify_book_snapshots
    from fixture_v2 import BOOKS

    if not ID.fullmatch(preview_id) or not re.fullmatch(r"reading-fixture-[a-f0-9]{12}", app_id):
        raise ValueError("unexpected v2 snapshot target")
    query = """
import hashlib, json, sys
from pymongo import MongoClient
app = sys.stdin.read().strip()
prefix = hashlib.sha256(app.encode()).hexdigest()[:8] + '__books__'
with MongoClient('mongodb://127.0.0.1:27017', serverSelectionTimeoutMS=2000) as client:
    database = client['mozaiks_preview']
    names = [name for name in database.list_collection_names()
             if name.rsplit('_' + prefix, 1)[-1] == 'books' and '_' + prefix in name]
    if len(names) != 1:
        raise RuntimeError('exact disposable Books store missing')
    rows = list(database[names[0]].find({'app_id': app}, {
        '_id': 0, 'book_id': 1, 'user_id': 1, 'marker': 1, 'reading_plan': 1, 'committed_plan_writes': 1
    }).limit(3))
    print(json.dumps(rows))
"""
    expected = {
        reader["book_id"]: (
            reader["subject"], f"Read one chapter from {BOOKS[reader['book_id']]}." if settled else None,
            int(settled),
        )
        for reader in readers
    }
    result = docker(["exec", "-i", preview_id, "python", "-IB", "-c", query], timeout=8, input=app_id + "\n")
    rows = json.loads(result.stdout)
    if diagnose:
        empty = {book: (subject, None, 0) for book, (subject, _, _) in expected.items()}
        for role, book in zip(("reader_a", "reader_b"), expected, strict=True):
            matching = [row for row in rows if row.get("book_id") == book]
            state = "unexpected"
            for label, want in (("one", expected[book]), ("zero", empty[book])):
                try:
                    verify_book_snapshots(matching, {book: want})
                except ValueError:
                    continue
                state = label
                break
            print(f"reading_plan_v2_mongo_{role}_writes={state}", flush=True)
    verify_book_snapshots(rows, expected)
    # Persist only the checked phase. Mongo row values stay in memory.
    name = "reading-v2-settled.json" if settled else "reading-v2-empty.json"
    with (root / name).open("x", encoding="utf-8") as stream:
        json.dump({"verified": True, "committedWrites": 2 if settled else 0}, stream)


def browser_phase_passed(error, phase):
    expected = {"phase": phase, "status": "passed"}
    for channel in (getattr(error, "stdout", None), getattr(error, "stderr", None)):
        if isinstance(channel, bytes):
            channel = channel.decode(errors="replace")
        for line in (channel or "").splitlines():
            try:
                if json.loads(line) == expected:
                    return True
            except ValueError:
                continue
    return False


def capture_failed_decline(root, *, error, docker, preview_id, app_id, readers):
    if not browser_phase_passed(error, "v2_decision_settled"):
        return
    status = "failed"
    try:
        phase_root = root / "v2-decline-after-error"
        phase_root.mkdir(mode=0o700)
        v2_mongo_snapshot(phase_root, docker=docker, preview_id=preview_id,
                          app_id=app_id, readers=readers, settled=False)
        status = "passed"
    except Exception:
        # The browser failure remains the primary exception.
        pass
    print(f"reading_plan_browser_phase=v2_mongo_decline_after_error result={status}", flush=True)


def capture_failed_persistence(root, *, error, docker, preview_id, app_id, readers, mode="confirm"):
    if mode == "seed" and not browser_phase_passed(error, "v2_seed_books_inserted"):
        return
    # Confirm is reached only after the strict seed snapshot passes in main.
    if mode == "confirm" and not (root / "v2-seed" / "reading-v2-empty.json").is_file():
        return
    status = "failed"
    try:
        phase_root = root / f"v2-{mode}-after-error"
        phase_root.mkdir(mode=0o700)
        v2_mongo_snapshot(phase_root, docker=docker, preview_id=preview_id,
                          app_id=app_id, readers=readers, settled=(mode == "confirm"), diagnose=(mode == "confirm"))
        status = "passed"
    except Exception:
        # The browser reload evidence remains independent and primary.
        pass
    print(f"reading_plan_browser_phase=v2_mongo_{mode}_after_error result={status}", flush=True)


async def main(root):
    from mozaiksai.core.artifacts import get_artifact_store
    from mozaiksai.core.artifacts.models import resolve_canonical_bundle_entry
    from mozaiksai.core.sandbox.preview_sessions import MongoPreviewStore, get_artifact_preview_sessions

    receipt = private_json(root, "reading-list-workbench.json")
    settings = private_json(root, "reading-callback-job.json")
    actor = private_json(root, "reading-callback-actor.json")
    print("reading_plan_callback_stage=draft_readback", flush=True)
    record = await get_artifact_store().get_build_record(app_id=receipt["appId"], build_record_id=receipt["artifactId"])
    if record is None or record.build_family != "app_bundle" or record.lifecycle_status != "draft":
        raise ValueError("registered fixture draft missing")
    archive = Path(record.commit_metadata.metadata["artifact_path"]).resolve(strict=True)
    if not archive.is_relative_to(root) or archive.stat().st_size > 80_000_000:
        raise ValueError("fixture archive is outside the disposable root or oversized")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if resolve_canonical_bundle_entry(record).sha256 != digest:
        raise ValueError("stored fixture archive digest mismatch")
    store = MongoPreviewStore()
    preview = verify_draft(receipt, record, await store.list(), digest,
                           record.canonical_inputs_version.get("workflow_bundle"))
    issuer = "http://127.0.0.1:18182/realms/native-fixture"
    failure = None
    try:
        print("reading_plan_callback_stage=preview_egress", flush=True)
        inventory, active = verify_namespace(receipt=receipt, preview_id=preview["session_id"], job=settings["job"],
            network_id=settings["networkId"], identity_id=settings["identityId"], image_id=settings["browserImage"])
        print("reading_plan_callback_stage=browser_callback", flush=True)
        if receipt.get("fixtureVersion") == "reader-v2":
            import sys

            sys.path.insert(0, str(Path(__file__).parent.with_name("reading-plan-approval-v2")))
            from fixture_v2 import BOOKS, PRODUCT_COMMIT, SOURCE_ARCHIVE_SHA256

            readers = private_json(root, "reading-synthetic-readers.json")
            if (receipt["productCommit"], receipt["sourceArchiveSha256"]) != (PRODUCT_COMMIT, SOURCE_ARCHIVE_SHA256):
                raise ValueError("v2 provenance mismatch")
            if ([reader["book_id"] for reader in readers] != list(BOOKS)
                    or len({actor["subject"], *(reader["subject"] for reader in readers)}) != 3
                    or any(not reader["username"].startswith("fixture-reader-") for reader in readers)):
                raise ValueError("independent v2 fixture readers required")
            positive = root / "reading-v2-positive.json"
            positive_only = positive.exists()
            if positive_only and private_json(root, positive.name) != {"positiveOnly": True}:
                raise ValueError("invalid positive-only fixture selection")
            persistence_only = (root / "reading-v2-persistence.json").exists()
            if persistence_only and (positive_only or private_json(root, "reading-v2-persistence.json") != {"persistenceOnly": True}):
                raise ValueError("invalid seeded persistence fixture selection")
            if persistence_only:
                modes = ("persistence_seed", "persistence_display")
            else:
                modes = ("seed", "confirm") if positive_only else ("seed", "cancel", "confirm")
            for mode in modes:
                if mode in {"confirm", "persistence_display"}:
                    # Setup and decline share the preview's 60-request rolling window.
                    # Let these synthetic requests expire before timing reader actions.
                    await asyncio.sleep(61)
                try:
                    run_callback(docker, receipt=receipt, active_preview=active, actor=actor,
                                 issuer=issuer, readers=readers, mode=mode, **inventory)
                except Exception as browser_error:
                    from contextlib import suppress

                    with suppress(Exception):
                        probe = ("import urllib.request; "
                                 "print(urllib.request.urlopen('http://127.0.0.1:18763/receipt', timeout=2).read().decode())")
                        counters = json.loads(docker(["exec", preview["session_id"], "python", "-IB", "-c", probe],
                                                     timeout=5).stdout)
                        requests, admitted = counters["requests"], counters["admitted"]
                        if type(requests) is int and type(admitted) is int and 0 <= admitted <= requests <= 9:
                            print(f"reading_plan_v2_model_requests={requests} admitted={admitted}", flush=True)
                    if mode == "cancel":
                        capture_failed_decline(root, error=browser_error, docker=docker,
                                               preview_id=preview["session_id"], app_id=receipt["appId"], readers=readers)
                    if mode in {"seed", "confirm"}:
                        capture_failed_persistence(root, error=browser_error, docker=docker,
                                                   preview_id=preview["session_id"], app_id=receipt["appId"], readers=readers, mode=mode)
                    if mode == "persistence_display":
                        status = "failed"
                        with suppress(Exception):
                            phase_root = root / "v2-persistence-display-after-error"
                            phase_root.mkdir(mode=0o700)
                            v2_mongo_snapshot(phase_root, docker=docker, preview_id=preview["session_id"],
                                              app_id=receipt["appId"], readers=readers, settled=True)
                            status = "passed"
                        print(f"reading_plan_browser_phase=v2_mongo_persistence_display_after_error result={status}", flush=True)
                    raise

                preview_id = preview["session_id"]
                count = {"seed": 0, "cancel": 3, "confirm": 6 if positive_only else 9,
                         "persistence_seed": 0, "persistence_display": 0}[mode]
                check = f"""
import json, time, urllib.error, urllib.request
for _ in range(15):
    try:
        with urllib.request.urlopen('http://127.0.0.1:18763/count/{count}', timeout=1) as receipt:
            assert receipt.status == 204
        break
    except urllib.error.HTTPError:
        time.sleep(0.2)
else:
    raise RuntimeError('synthetic physical request count mismatch')
with urllib.request.urlopen('http://127.0.0.1:18763/receipt', timeout=1) as receipt:
    assert json.load(receipt) == {{'requests': {count}, 'admitted': {count}}}
"""
                if persistence_only:
                    check = ("import json, urllib.request; "
                             "assert json.load(urllib.request.urlopen('http://127.0.0.1:18763/receipt', timeout=2)) "
                             "== {'requests': 0, 'admitted': 0}")
                docker(["exec", preview_id, "python", "-IB", "-c", check], timeout=8)
                if persistence_only:
                    print("reading_plan_v2_persistence_relay_requests=0 admitted=0", flush=True)
                else:
                    print(f"reading_plan_v2_model_requests={count} admitted={count}", flush=True)
                # Keep the phase's independent write-count check attributable.
                phase_root = root / ("v2-" + mode)
                phase_root.mkdir(mode=0o700)
                v2_mongo_snapshot(phase_root, docker=docker, preview_id=preview_id,
                                  app_id=receipt["appId"], readers=readers, settled=(mode == "confirm" or persistence_only),
                                  diagnose=(mode == "confirm"))
                print(f"reading_plan_browser_phase=v2_mongo_{mode} result=passed", flush=True)
        else:
            run_callback(docker, receipt=receipt, active_preview=active, actor=actor,
                         issuer=issuer, **inventory)
    except BaseException as error:
        failure = error
        raise
    finally:
        phase = "client_deregistration"
        try:
            await get_artifact_preview_sessions().stop(preview["sandbox_id"])
            # The registrar verifies exact client absence during stop, before
            # the preview container hosting the issuer relay is removed.
            if preview.get("keycloak_issuer") != issuer:
                raise RuntimeError("exact preview client registration unconfirmed")
            print("reading_plan_browser_phase=client_deregistration result=passed", flush=True)
            phase = "preview_cleanup"
            if any(row.get("sandbox_id") == preview["sandbox_id"] for row in await store.list()):
                raise RuntimeError("exact preview teardown unconfirmed")
            if docker(["container", "ls", "-aq", "--no-trunc", "--filter", f"id={preview['session_id']}"],
                      timeout=10).stdout.strip():
                raise RuntimeError("exact preview container remains")
            print("reading_plan_browser_phase=preview_cleanup result=passed", flush=True)
        except Exception:
            print(f"reading_plan_browser_phase={phase} result=failed", flush=True)
            if failure is None:
                raise
    print("reading_plan_signed_callback=passed", flush=True)


if __name__ == "__main__":
    try:
        require_public_job(os.environ, sys.platform)
        job_root = Path(sys.argv[1]).resolve(strict=True)
        if not job_root.is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)):
            raise ValueError("fixture root must be runner-owned scratch")
        asyncio.run(main(job_root))
    except Exception as error:
        print(f"reading_plan_callback_launch=failed category={type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
