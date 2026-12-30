"""A management credential must not authorize a customer's renewal choices."""

from __future__ import annotations

import pytest

from mozaiksai.core.billing import subscriber_authority as authority


def test_subscription_decision_proof_binds_every_field_and_expires(monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(authority.time, "time", lambda: now)
    decision = {
        "review_id": "a" * 64, "user_id": "subscriber", "action": "switch", "plan_id": "pro",
        "version": 2, "tenant_id": "company", "workspace_id": "team",
    }
    params = dict(key="fixture", app_id="app", operation="decision", payload=decision)
    proof = authority.create_subscriber_proof(**params)
    verify = authority.verify_subscriber_proof
    assert verify(proof, **{**params, "payload": dict(reversed(list(decision.items())))})
    for field in decision:
        assert not verify(proof, **{**params, "payload": {**decision, field: "changed"}})
    for change in ({"key": "wrong"}, {"app_id": "another"}, {"operation": "review"}):
        assert not verify(proof, **{**params, **change})
    for invalid in ("", "v2." + proof, proof + "a", "v1.0.invalid"):
        assert not verify(invalid, **params)
    for delta in (-91, 91):
        monkeypatch.setattr(authority.time, "time", lambda delta=delta: now + delta)
        assert not verify(proof, **params)


def test_missing_deployment_identity_never_produces_a_proof(monkeypatch):
    monkeypatch.delenv("INTERNAL_API_KEY", raising=False)
    with pytest.raises(ValueError):
        authority.deployment_subscriber_proof(app_id="app", operation="review", payload={"user_id": "buyer"})
