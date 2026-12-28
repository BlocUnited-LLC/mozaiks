"""Provider-free checks of witness boundaries. No simulated browser verdicts."""

import io
import json
import secrets
import sys
from urllib.parse import urlencode

import pytest

from scripts.reference_lending import browser

BASE = "http://127.0.0.1:52141"
ISSUER = "http://127.0.0.1:52142/realms/library"
SANDBOX = "a" * 32
PARAMS = {"tool_id": "tool-1", "requested_start_date": "2027-01-07",
          "requested_duration_days": 2, "reason": "Repair the library shelf"}
PENDING = {**PARAMS, "borrow_request_id": "r1", "requester_user_id": "member-a", "status": "pending",
           "created_at": "2027-01-03T12:00:00+00:00", "updated_at": "2027-01-03T12:00:00+00:00"}
APPROVED = {**PENDING, "status": "approved", "updated_at": "2027-01-03T12:01:00+00:00"}


def test_rehearsal_binds_identity_uri_to_exact_disposable_preview():
    path = ISSUER + "/protocol/openid-connect/auth?"
    params = {"client_id": "mozaiks-preview-" + SANDBOX, "redirect_uri": BASE + "/auth/callback",
              "response_type": "code", "code_challenge_method": "S256", "state": "state",
              "nonce": "nonce", "code_challenge": "challenge"}
    url = path + urlencode(params)
    browser._check_oidc(url, ISSUER, BASE, SANDBOX)
    for wrong in (url.replace(ISSUER, BASE), url + "&client_id=other",
                  url.replace(SANDBOX, "b" * 32), url.replace("52141", "52143"),
                  url.replace("S256", "plain"), url.replace("state=state", "state=")):
        with pytest.raises(ValueError, match="callback"):
            browser._check_oidc(wrong, ISSUER, BASE, SANDBOX)


def test_member_denial_must_identify_the_permission_and_exact_action():
    detail = {"error_code": "PERMISSION_DENIED", "module": "borrowing", "action": "approve_borrow_request"}
    browser._check_denial(403, {"detail": detail})
    for status, rejected in ((401, detail), (200, detail), (403, "wrong app"),
                             (403, {**detail, "error_code": "TOKEN_USAGE_DENIED"}),
                             (403, {**detail, "action": "list_borrow_requests"}),
                             (403, {**detail, "module": "other"})):
        with pytest.raises(ValueError, match="denial"):
            browser._check_denial(status, {"detail": rejected})


def test_record_is_versioned_conserved_and_still_visible_to_both_roles():
    browser._check_created(PENDING, PARAMS, "member-a")
    browser._check_approved(PENDING, APPROVED)
    assert browser.row_sha256(APPROVED) == browser.row_sha256(dict(reversed(APPROVED.items())))
    assert browser.row_sha256(APPROVED) != browser.row_sha256(PENDING)
    for delta in ({"requester_user_id": "peer"}, {"requested_duration_days": 5},
                  {"requested_start_date": "2027-01-08"}, {"tool_id": "tool-2"}):
        with pytest.raises(ValueError):
            browser._check_created({**PENDING, **delta}, PARAMS, "member-a")
        with pytest.raises(ValueError):
            browser._check_approved(PENDING, {**APPROVED, **delta})
    for delta in ({"borrow_request_id": "r2"}, {"status": "pending"}, {"updated_at": PENDING["updated_at"]},
                  {"updated_at": "2027-01-02T12:00:00+00:00"}):
        with pytest.raises(ValueError):
            browser._check_approved(PENDING, {**APPROVED, **delta})
    for permission in (False, True):
        browser._check_list({"items": [APPROVED], "can_approve": permission}, permission, APPROVED)
        with pytest.raises(ValueError):
            browser._check_list({"items": [APPROVED], "can_approve": not permission}, permission, APPROVED)
        for wrong in ([], [PENDING], [APPROVED, APPROVED], [{**APPROVED, "borrow_request_id": "r2"}],
                      [APPROVED, {**PENDING, "borrow_request_id": "r3"}]):
            with pytest.raises(ValueError):
                browser._check_list({"items": wrong, "can_approve": permission}, permission, APPROVED)


@pytest.mark.parametrize("issuer,other", [
    ("https://example.org/realms/test", "different"),
    (ISSUER + "?external=1", "different"), (ISSUER, "same"),
])
def test_cli_rejects_unknown_issuer_and_duplicate_account_before_docker(
    monkeypatch, tmp_path, capsys, issuer, other,
):
    evidence = tmp_path / "report"
    monkeypatch.setattr(sys, "argv", ["browser", "--sandbox-id", SANDBOX,
                                    "--issuer", issuer, "--evidence-dir", str(evidence)])
    sentinel = secrets.token_hex(16)
    accounts = {"member": {"username": "same", "password": sentinel},
                "coordinator": {"username": other, "password": sentinel}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(accounts)))
    assert browser.main() == 1
    output = capsys.readouterr()
    assert not output.out and output.err == "Lending browser qualification failed\n"
    assert not evidence.exists()
    for account in accounts.values():
        assert sentinel not in repr(browser.Login(**account))
