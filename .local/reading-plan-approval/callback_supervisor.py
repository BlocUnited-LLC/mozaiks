"""Pass the verified registration and synthetic identity to the isolated browser."""
import json
import re
import subprocess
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


PRIVACY_PHASE_PATTERN = r"v2_privacy_(?:reader_a|reader_b)_(?:foreign_write|foreign_read|own_readback)"
SEED_HTTP_PATTERN = r"v2_seed_(?:(?:owner|reader_a|reader_b)_(?:navigation|token)|(?:reader_a|reader_b)_insert)"
SEED_PHASE_PATTERN = (
    rf"(?:{SEED_HTTP_PATTERN}|v2_seed_(?:owner|reader_a|reader_b)_(?:context|login|identity)|v2_seed_distinct_contexts)"
)

READBACK_OUTCOMES = r"(?:matched|not_ready|rate_backoff|retry_after_unavailable|deadline|unexpected|timeout|request_error)"
READBACK_LIMIT_FIELDS = ("retry_after", "limit", "remaining", "reset")
READBACK_RECEIPT = (
    rf"reading_plan_v2_readback_reader=[ab] attempt=(?:[1-9]|1[0-2]) "
    rf"http=(?:[1-5][0-9]{{2}}|none) outcome={READBACK_OUTCOMES}"
    + "".join(rf"(?: {field}=[0-9]{{1,9}})?" for field in READBACK_LIMIT_FIELDS)
)

APPROVAL_RECEIPT = (
    r"reading_plan_v2_approval_reader=[ab] sent=(?:yes|no) "
    r"http=(?:[1-5][0-9]{2}|none) dismissed=(?:yes|no)"
    + "".join(rf"(?: {field}=[0-9]{{1,9}})?" for field in READBACK_LIMIT_FIELDS)
)


RELOAD_STEPS = r"(?:navigation|reload|session|read)"
RELOAD_OUTCOMES = r"(?:headers|passed|navigation|timeout|session|evaluation|token|fetch|fetch_timeout|parse)"
RELOAD_RECEIPT = (
    rf"reading_plan_v2_reload_reader=[ab] step={RELOAD_STEPS} outcome={RELOAD_OUTCOMES} "
    r"http=(?:[1-5][0-9]{2}|none) elapsed_ms=[0-9]{1,6} remaining_ms=[0-9]{1,6}"
    + "".join(rf"(?: {field}=[0-9]{{1,9}})?" for field in READBACK_LIMIT_FIELDS)
)


BOOKS_VIEW_PREFIX = r"reading_plan_v2_books_reader=[ab] view=(?:initial|reload) "
BOOKS_TIMING = r"(?:identity|schema|list|cell|timeout_loading|timeout_other|late_cell|still_missing)"
BOOKS_SIGNAL = (
    r"(?:external|shell|theme|me|books|schema|api|document|script|asset|module_error|react_error|page_error"
    r"|at_books|at_login|at_callback|at_other|at_issuer|body|blank|vite_overlay|mounted|alert|status"
    r"|button|auth_adapter|loading_app|sign_in|title|denied|closed"
    r"|mime_html|mime_other|bad_mime|csp_error|cors_error|resource_error|load_error|console_error"
    r"|script_(?:main|vite|app|deps|fs|react|workflow|css|asset|unknown)"
    r"|net_(?:aborted|connection_refused|connection_closed|connection_reset|connection_aborted"
    r"|insufficient_resources|out_of_memory|cache_miss|failed|file_not_found|content_length_mismatch"
    r"|invalid_chunked_encoding|empty_response|timed_out|network_changed|http_response_code_failure"
    r"|blocked_by_response|blocked_by_client|address_unreachable|other))"
)
BOOKS_VIEW_RECEIPT = BOOKS_VIEW_PREFIX + (
    r"(?:target=(?:schema|list) (?:event=start|event=response http=[1-5][0-9]{2}"
    r"|event=failed category=(?:aborted|timeout|network))"
    r"|event=space tmp_mib=[0-9]{1,4} shm_mib=[0-9]{1,4}"
    rf"|event=signal kind={BOOKS_SIGNAL} code=(?:0|[1-5][0-9]{{2}}) remaining=(?:none|[0-9]{{1,4}}) ms=[0-9]{{1,6}}"
    rf"|event=timing point={BOOKS_TIMING} elapsed_ms=[0-9]{{1,6}}"
    r"|event=view loading=[01] error=[01] table=[01] own=[01] peer=[01])"
)


BOOKS_SHAPE_RECEIPT = BOOKS_VIEW_PREFIX + (
    r"(?:target=schema event=shape identity=[01] binding=[01] column=[01]"
    r"|target=list event=shape envelope=(?:unexpected|over_limit|items rows=[0-8] own=[01] peer=[01]"
    r" cell=(?:no_row|missing|null|wrong_type|empty|text))"
    r"|target=(?:schema|list) event=body_unavailable reason=(?:size|timeout|json|read))"
)


BROWSER_PHASES = frozenset({
    "browser_import", "fixture_handoff", "preview_http_preflight", "credentialless_browser_start", "preview_login",
    "preview_navigation", "preview_login_action", "issuer_redirect",
    "signed_callback", "token_exchange", "authorized_preview_read", "browser_close", "v2_seed", "v2_persistence_seed", "v2_persistence_seed_writes", "v2_persistence_display", "v2_seed_books_inserted", "v2_cancel", "v2_confirm", "v2_reader_sign_in",
    "v2_owned_row", "v2_select_radio", "v2_workflow_button", "v2_workflow_trigger", "v2_workflow_socket",
    "v2_approval_heading", "v2_approval_proposal", "v2_decision_click", "v2_decision_settled", "v2_approve_card_closed", "v2_approve_terminal_reply", "v2_reader_window", "v2_reader_reclaim", "v2_approve_own_session", "v2_approve_own_readback", "v2_reload_readback", "v2_decline_terminal", "v2_reload_books_ready", "v2_confirm_reader_a", "v2_confirm_reader_b", "v2_confirm_privacy", "v2_persist_reader_a", "v2_persist_reader_b", "v2_reload_goto", "v2_reload_document", "v2_reload_auth", "v2_reload_fetch",
})


def browser_receipt(output, *, expected_phase=None):
    if not isinstance(output, str):
        return False
    complete = False
    for line in output.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if not isinstance(value, dict) or not isinstance(value.get("phase"), str):
            continue
        if value["phase"] == "v2_books_view":
            reader, view, event = (value.get(key) for key in ("reader", "view", "event"))
            if reader not in ("a", "b") or view not in ("initial", "reload"):
                continue
            prefix = f"reading_plan_v2_books_reader={reader} view={view}"
            if event == "space":
                tmp, shm = value.get("tmp"), value.get("shm")
                if all(type(v) is int and 0 <= v <= 9999 for v in (tmp, shm)):
                    print(f"{prefix} event=space tmp_mib={tmp} shm_mib={shm}", flush=True)
            elif event == "signal":
                kind, code, remaining, ms = (value.get(key) for key in ("kind", "code", "remaining", "ms"))
                if (isinstance(kind, str) and re.fullmatch(BOOKS_SIGNAL, kind)
                        and type(code) is int and (code == 0 or 100 <= code <= 599)
                        and (remaining is None or type(remaining) is int and 0 <= remaining <= 9999)
                        and type(ms) is int and 0 <= ms <= 999999):
                    count = remaining if remaining is not None else "none"
                    print(f"{prefix} event=signal kind={kind} code={code} remaining={count} ms={ms}", flush=True)
            elif event == "timing":
                point, elapsed = value.get("point"), value.get("elapsed")
                if (view == "reload" and isinstance(point, str) and re.fullmatch(BOOKS_TIMING, point)
                        and type(elapsed) is int and 0 <= elapsed <= 999999):
                    print(f"{prefix} event=timing point={point} elapsed_ms={elapsed}", flush=True)
            elif event == "view":
                fields = ("loading", "error", "table", "own", "peer")
                if all(type(value.get(key)) is bool for key in fields):
                    print(prefix + " event=view " + " ".join(f"{key}={int(value[key])}" for key in fields), flush=True)
            elif value.get("target") in ("schema", "list"):
                base = f"{prefix} target={value['target']}"
                status, category = value.get("status"), value.get("category")
                if event == "shape":
                    if value["target"] == "schema":
                        fields = ("identity", "binding", "column")
                        if all(type(value.get(key)) is bool for key in fields):
                            print(base + " event=shape " + " ".join(f"{key}={int(value[key])}" for key in fields), flush=True)
                    else:
                        envelope, count, own, peer, cell = (
                            value.get(key) for key in ("envelope", "rows", "own", "peer", "cell")
                        )
                        if envelope in ("unexpected", "over_limit"):
                            print(f"{base} event=shape envelope={envelope}", flush=True)
                        elif (envelope == "items" and type(count) is int and 0 <= count <= 8
                              and type(own) is bool and type(peer) is bool
                              and cell in ("no_row", "missing", "null", "wrong_type", "empty", "text")):
                            print(f"{base} event=shape envelope=items rows={count} own={int(own)} "
                                  f"peer={int(peer)} cell={cell}", flush=True)
                elif event == "body_unavailable" and value.get("reason") in ("size", "timeout", "json", "read"):
                    print(f"{base} event=body_unavailable reason={value['reason']}", flush=True)
                elif event == "start":
                    print(f"{base} event=start", flush=True)
                elif event == "response" and type(status) is int and 100 <= status <= 599:
                    print(f"{base} event=response http={status}", flush=True)
                elif event == "failed" and category in ("aborted", "timeout", "network"):
                    print(f"{base} event=failed category={category}", flush=True)
            continue
        if value["phase"] == "v2_reload_boundary":
            reader, step, outcome, status, elapsed, remaining, limits = (
                value.get(key) for key in ("reader", "step", "outcome", "httpStatus", "elapsed_ms", "remaining_ms", "limits")
            )
            if (reader in ("a", "b") and isinstance(step, str) and re.fullmatch(RELOAD_STEPS, step)
                    and isinstance(outcome, str) and re.fullmatch(RELOAD_OUTCOMES, outcome)
                    and ((type(status) is int and 100 <= status <= 599) if outcome == "headers" else status is None)
                    and type(elapsed) is int and type(remaining) is int
                    and 0 <= elapsed <= 150000 and 0 <= remaining <= 150000 and elapsed + remaining in (90000, 150000)
                    and isinstance(limits, dict)):
                numeric = "".join(
                    f" {field}={limits[field]}" for field in READBACK_LIMIT_FIELDS
                    if status is not None and type(limits.get(field)) is int and 0 <= limits[field] <= 999_999_999
                )
                print(f"reading_plan_v2_reload_reader={reader} step={step} outcome={outcome} "
                      f"http={status if status is not None else 'none'} elapsed_ms={elapsed} "
                      f"remaining_ms={remaining}{numeric}", flush=True)
            continue
        if value["phase"] == "v2_approval_boundary":
            reader, sent, status, dismissed, limits = (
                value.get(key) for key in ("reader", "sent", "httpStatus", "dismissed", "limits")
            )
            if (reader in ("a", "b") and type(sent) is bool and type(dismissed) is bool
                    and (status is None or (sent and type(status) is int and 100 <= status <= 599))
                    and (sent or not dismissed) and isinstance(limits, dict)):
                numeric = "".join(
                    f" {field}={limits[field]}" for field in READBACK_LIMIT_FIELDS
                    if status is not None and type(limits.get(field)) is int and 0 <= limits[field] <= 999_999_999
                )
                print(f"reading_plan_v2_approval_reader={reader} sent={'yes' if sent else 'no'} "
                      f"http={status if status is not None else 'none'} "
                      f"dismissed={'yes' if dismissed else 'no'}{numeric}", flush=True)
            continue
        if value["phase"] in BROWSER_PHASES or re.fullmatch(SEED_PHASE_PATTERN, value["phase"]) or re.fullmatch(PRIVACY_PHASE_PATTERN, value["phase"]):
            phase = value["phase"]
            status = value.get("httpStatus")
            if (phase in {"preview_navigation", "v2_workflow_trigger", "v2_reload_readback", "v2_reload_document", "v2_approve_own_readback"} or re.fullmatch(SEED_HTTP_PATTERN, phase) or re.fullmatch(PRIVACY_PHASE_PATTERN, phase)) and type(status) is int and 100 <= status <= 599:
                receipt = "preview_navigation" if phase == "preview_navigation" else phase
                print(f"reading_plan_{receipt}_http={status}", flush=True)
            if phase == "v2_approve_own_readback" and "attempt" in value:
                reader, attempt, outcome = (value.get(key) for key in ("reader", "attempt", "outcome"))
                limits = value.get("limits")
                if (reader in ("a", "b") and type(attempt) is int and 1 <= attempt <= 12
                        and isinstance(outcome, str) and re.fullmatch(READBACK_OUTCOMES, outcome)
                        and (status is None or (type(status) is int and 100 <= status <= 599))
                        and isinstance(limits, dict)):
                    numeric = "".join(
                        f" {field}={limits[field]}" for field in READBACK_LIMIT_FIELDS
                        if type(limits.get(field)) is int and 0 <= limits[field] <= 999_999_999
                    )
                    print(f"reading_plan_v2_readback_reader={reader} attempt={attempt} "
                          f"http={status if status is not None else 'none'} outcome={outcome}{numeric}", flush=True)
            category = value.get("category")
            if phase.startswith("v2_") and value.get("status") == "failed" and category in ("timeout", "assertion", "error", "navigation-aborted", "target-closed"):
                print(f"reading_plan_browser_error={phase} category={category}", flush=True)
            if value.get("status") in ("failed", "passed"):
                print(f"reading_plan_browser_phase={phase} result={value['status']}", flush=True)
            if expected_phase is None and value == {"phase": "authorized_preview_read", "signedCallback": True, "ownerRead": True}:
                print("reading_plan_browser_phase=authorized_preview_read result=passed", flush=True)
                complete = True
            if expected_phase is not None and value == {"phase": expected_phase, "status": "passed"}:
                complete = True
    return complete


def run_callback(docker, *, receipt, active_preview, actor, issuer, readers=None, mode=None, **inventory):
    """Use the host owner's bounded Docker command runner, never a mounted socket."""
    data = callback_input(receipt=receipt, active_preview=active_preview, actor=actor, issuer=issuer)
    if mode is not None:
        if receipt.get("fixtureVersion") != "reader-v2" or mode not in {"seed", "cancel", "confirm", "persistence_seed", "persistence_display"}:
            raise ValueError("unexpected reader fixture mode")
        data = json.loads(data)
        data.update(mode=mode, readers=readers)
        data = json.dumps(data)
    command = browser_command(**inventory)
    name = inventory["job"] + "-browser"
    phase = "container_create"
    failure = None
    try:
        result = docker(command[1:], timeout=20)
        container_id = result.stdout.strip()
        if not ID.fullmatch(container_id):
            raise RuntimeError("invalid callback container ID")
        print("reading_plan_browser_phase=container_create result=passed", flush=True)
        phase = "container_attach"
        outcome = docker(["start", "-ai", container_id], input=data + "\n", timeout=150 if mode == "confirm" else 90)
        if not browser_receipt(outcome.stdout, expected_phase=f"v2_{mode}" if mode else None):
            raise RuntimeError("missing exact signed callback receipt")
    except BaseException as error:
        failure = error
        if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
            browser_receipt(error.stdout)
            browser_receipt(error.stderr)
        print(f"reading_plan_browser_phase={phase} result=failed", flush=True)
        raise
    finally:
        try:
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
            print("reading_plan_browser_phase=container_cleanup result=passed", flush=True)
        except Exception:
            print("reading_plan_browser_phase=container_cleanup result=failed", flush=True)
            if failure is None:
                raise
