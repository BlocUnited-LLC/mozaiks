"""Run the normal validator on the sealed child without a browser or a preview."""
import base64
import json
import os
import re
from pathlib import Path
import subprocess
import sys

import httpx


def emit(phase, **data):
    print(json.dumps({"phase": phase, **data}), flush=True)


def require(condition):
    if not condition:
        raise RuntimeError("probe_gate_failed")


def check_id(value):
    if not isinstance(value, str):
        return "unknown_check"
    if re.fullmatch(
        r"(?:boot|smoke|fixtures|subscriptions)\.[a-z_]{1,32}"
        r"|(?:crud|fixture|role)\.(?:books?|reading_plan|reading_plans)(?:\.[a-z_]{1,32}){1,3}",
        value,
    ):
        return value
    return "other_check"


# Exact classes only. Never forward the exception detail or a captured class
# outside this list, even when it resembles an ordinary Python class name.
OBSERVER_ERROR_CLASSES = frozenset({
    "AssertionError", "AttributeError", "ConfigurationError", "ConnectionError",
    "ConnectionFailure", "ConnectError", "ConnectTimeout", "DatabaseError",
    "FileNotFoundError", "HTTPStatusError", "ImportError", "InvalidOperation",
    "JSONDecodeError", "KeyError", "ModuleNotFoundError", "NotImplementedError",
    "OSError", "OperationFailure", "PermissionError", "ReadError", "ReadTimeout",
    "RemoteProtocolError", "RuntimeError", "ServerSelectionTimeoutError",
    "TimeoutError", "TypeError", "ValidationError", "ValueError",
})


def observer_category(row):
    if row.get("check") != "smoke.error" or row.get("status") != "failed":
        return None
    message = row.get("message")
    if not isinstance(message, str):
        return ("unclassified", "unknown")
    for prefix, phase in (
        ("The external observer could not complete: ", "external_observer"),
        ("The runtime smoke could not complete: ", "runtime_smoke"),
    ):
        if message.startswith(prefix):
            name, separator, _ = message[len(prefix):].partition(":")
            return (phase, name if separator and name in OBSERVER_ERROR_CLASSES else "unknown")
    return ("unclassified", "unknown")


def create_outcome(row):
    if row.get("check") != "crud.books.books.a_create":
        return None
    if row.get("status") == "passed":
        return {"branch": "stored_owned_record", "http": None}
    details = row.get("details") or {}
    provenance = details.get("input_provenance") or {}
    http = provenance.get("http_status")
    http = http if type(http) is int and 100 <= http <= 599 else None
    message = row.get("message")
    message = message if isinstance(message, str) else ""
    if "expected 2xx with the created record" in message:
        branch = "non_2xx"
    elif "without the record id" in message:
        branch = "missing_id"
        match = re.search(r"returned (2[0-9]{2}) without the record id", message)
        http = int(match[1]) if match else None
    elif "but no stored " in message:
        branch = "missing_db_record"
    elif "record user A created stores owner field" in message:
        branch = "wrong_owner"
    else:
        branch = "unknown"
    return {"branch": branch, "http": http}


def main():
    scratch, username, issuer = sys.argv[1:]
    scratch = Path(scratch)
    require(issuer == "http://127.0.0.1:8188/realms/native-fixture")
    require(username.startswith("fixture-"))
    password = os.environ.pop("PROBE_PASSWORD")
    origin = "http://127.0.0.1:8187"
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=65) as client:
        def authenticate():
            result = client.post(issuer + "/protocol/openid-connect/token", timeout=10, data={
                "client_id": "native-studio", "grant_type": "password",
                "username": username, "password": password,
            })
            emit("validator_owner_auth", status=result.status_code)
            require(result.status_code == 200)
            token = result.json()["access_token"]
            encoded = token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
            require(claims["iss"] == issuer and bool(claims["sub"]))
            return token, claims["sub"]

        token, subject = authenticate()
        handoff = scratch / "owner-session.json"
        with os.fdopen(os.open(handoff, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
            json.dump({"origin": origin, "subject": subject, "access_token": token}, file)
        root = str(Path.cwd())
        seed = subprocess.run([
            sys.executable, "-B", "-m", "pytest", "-q", "-s", "--basetemp", str(scratch / "pytest"),
            "-o", "addopts=", "-p", "no:cacheprovider", "--tb=short",
            ".local/transport-check/test_joined_relay_studio.py::test_joined_relay_studio_fixture_boundary",
        ], timeout=45, capture_output=True, text=True, env={
            "PATH": os.environ["PATH"], "PYTHON_DOTENV_DISABLED": "1",
            "PYTHONPATH": root + ":.local/reading-list-mongo:.local/transport-check",
            "OPENAI_API_KEY": "synthetic-only", "LLM_PRIMARY_API_KEY": "synthetic-only",
            "LLM_PRIMARY_API_TYPE": "openai", "LLM_MAX_TOKENS": "4096",
            "MOZAIKS_STUDIO_OPENAI_BOUNDED_CATALOG_URL": "http://fixture.invalid/v1",
            "MOZAIKS_WORKFLOWS_PATH": root + "/factory_app/workflows",
            "MOZAIKS_GENERATED_ARTIFACTS_PATH": str(scratch / "generated"),
            "MONGO_URI": "mongodb://127.0.0.1:27028/mozaiksai", "MOZAIKS_LLM_CONFIG_SKIP_MONGO": "1",
            "MOZAIKS_STUDIO_OPENAI_MODEL": "gpt-6-luna", "MOZAIKS_STUDIO_OPENAI_USE_RESPONSES_API": "false",
            "MOZAIKS_STUDIO_OPENAI_REASONING_EFFORT": "none", "MOZAIKS_CHECK_READING_LIST_PREVIEW_ADMISSION": "1",
            "MOZAIKS_READING_LIST_DISPOSABLE_OWNER_HANDOFF": str(handoff),
            "MOZAIKS_RUN_READING_LIST_REAL_MONGO": "1",
        })
        emit("validator_exact_pair_seed", exit_code=seed.returncode)
        require(seed.returncode == 0 and "owned_reading_list_database_absent=true" in seed.stdout)
        pair = json.loads((scratch / "reading-artifact-pair.json").read_text())
        parent, child = pair["parent"], pair["child"]
        require(parent["appId"] == child["appId"] and parent["buildRegistryId"] == child["buildRegistryId"])
        require(child["parentArtifactId"] == parent["artifactId"] and parent["artifactId"] != child["artifactId"])
        require(all(re.fullmatch(r"[a-zA-Z0-9_-]+", child[key]) for key in ("artifactId", "buildRegistryId")))
        require(all(re.fullmatch(r"[a-f0-9]{64}", item["sha256"]) for item in (parent, child)))
        require(parent["sha256"] != child["sha256"] and parent["inputs"] == child["inputs"])
        token, current_subject = authenticate()
        require(current_subject == subject)
        client.headers["Authorization"] = "Bearer " + token
        path = origin + "/api/studio/build/artifacts/" + child["artifactId"]
        query = {"build_registry_id": child["buildRegistryId"]}
        # Never accept or open a preview in this diagnostic.
        result = client.post(path + "/revalidate", params=query)
        emit("validator_revalidation", status=result.status_code)
        require(result.status_code == 200)
        saved = client.get(path + "/bundle", params=query)
        require(saved.status_code == 200)
        bundle = saved.json()
        require(bundle["artifact_version_id"] == child["artifactId"] and bundle["app_id"] == child["appId"])
        workbench = bundle["workbench"]
        acceptance = workbench.get("integration_test_result") or {}
        smoke = acceptance.get("app_runtime_smoke") or {}
        states = {"passed", "failed", "pending", "skipped", "not_run"}
        def state(value):
            return value if isinstance(value, str) and value in states else "unknown"
        rows = smoke.get("results") or []
        categories = sorted({category for row in rows if (category := observer_category(row)) is not None})
        failures = sorted({check_id(row.get("check")) for row in rows if row.get("status") == "failed"})
        not_run = sorted({check_id(row.get("check")) for row in rows if row.get("status") == "not_run"})
        emit("validator_persisted_child_evidence", smoke=state(smoke.get("status")),
             bundle=state(acceptance.get("status")), build=state(workbench.get("app_validation_status")),
             failed_checks=failures[:25], not_run_checks=not_run[:25],
             book_create=[outcome for row in rows if (outcome := create_outcome(row)) is not None],
             observer_errors=[{"phase": phase, "class": name} for phase, name in categories],
             cleanup_failure_check=any(row.get("check") == "smoke.cleanup" and row.get("status") == "failed" for row in rows),
             boot_http_ready=any(row.get("check") == "boot.http_ready" and row.get("status") == "passed" for row in rows),
             smoke_image_bound=bool(smoke.get("validator_image_id")),
             source_bound=bool(smoke.get("source_content_sha256")),
             observer_completed=smoke.get("observer_completion_verified") is True,
             observer_cleanup=smoke.get("observer_cleanup_verified") is True)
        require(smoke.get("status") == "passed" and workbench.get("app_validation_status") == "passed")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        emit("validator_probe_exit", category=type(error).__name__)
        sys.exit(1)
