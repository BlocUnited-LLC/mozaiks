"""Bind a signed-in customer's review or decision to their managed deployment.

This is a second requirement alongside connector authentication. The runtime
derives the subscriber scope from authenticated context. The receiver still
checks the review version, its owner, the available actions and idempotency.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import time
from typing import Any

_HEADER = re.compile(r"v1\.([0-9]{10})\.([a-f0-9]{64})")


def _signature(key: str, app_id: str, operation: str, payload: dict[str, Any], timestamp: int) -> str:
    if not key or not app_id or operation not in {"review", "decision"} or not payload.get("user_id"):
        raise ValueError("A subscriber request needs a configured deployment and authenticated scope.")
    body = json.dumps(
        ["mozaiks.subscriber.v1", timestamp, app_id, operation, payload],
        sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    ).encode("ascii")
    return hmac.digest(key.encode("utf-8"), body, "sha256").hex()


def create_subscriber_proof(
    *, key: str, app_id: str, operation: str, payload: dict[str, Any],
) -> str:
    timestamp = int(time.time())
    return f"v1.{timestamp}.{_signature(key, app_id, operation, payload, timestamp)}"


def deployment_subscriber_proof(*, app_id: str, operation: str, payload: dict[str, Any]) -> str:
    return create_subscriber_proof(
        key=os.getenv("INTERNAL_API_KEY", "").strip(), app_id=app_id, operation=operation, payload=payload,
    )


def verify_subscriber_proof(
    proof: str, *, key: str, app_id: str, operation: str, payload: dict[str, Any],
) -> bool:
    match = _HEADER.fullmatch(proof) if isinstance(proof, str) else None
    if not match:
        return False
    timestamp = int(match[1])
    if abs(int(time.time()) - timestamp) > 90:
        return False
    try:
        expected = _signature(key, app_id, operation, payload, timestamp)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(match[2], expected)
