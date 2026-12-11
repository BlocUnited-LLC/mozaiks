"""Synthetic inputs for the separately versioned Reading Plan rehearsal."""

from copy import deepcopy
from uuid import uuid4
import secrets

BOOKS = {
    "fixture-reader-a-book": "SYNTHETIC_BOOK_MARKER_A",
    "fixture-reader-b-book": "SYNTHETIC_BOOK_MARKER_B",
}
SOURCE_ARCHIVE_SHA256 = "e483d9166065474506580520b875dcc80c2835129d25bf5106ae45280e88fea4"
PRODUCT_COMMIT = "08d05134fb7b7bbb29d080d4e39df5531b1d8dd8"
# Three user journeys (A cancel, A approve, B approve), with one bounded
# read-tool turn, proposal-tool turn and terminal turn per journey.
MODEL_REQUEST_LIMIT = 9


def reader_identities():
    return [
        {"subject": str(uuid4()), "username": f"fixture-reader-{side}-{uuid4().hex[:10]}",
         "password": secrets.token_urlsafe(24), "book_id": f"fixture-reader-{side}-book"}
        for side in ("a", "b")
    ]


def realm_with_readers(realm, readers):
    existing = deepcopy(realm)
    users = existing["users"]
    if len(readers) != 2 or {reader["book_id"] for reader in readers} != set(BOOKS):
        raise ValueError("fixture requires two distinct synthetic books")
    identities = [user.get("id") for user in users if user.get("id")]
    identities.extend(reader["subject"] for reader in readers)
    names = [user["username"] for user in users] + [reader["username"] for reader in readers]
    if len(set(identities)) != len(identities) or len(set(names)) != len(names):
        raise ValueError("fixture accounts must be independent")
    for reader in readers:
        name = reader["username"]
        if not name.startswith("fixture-reader-"):
            raise ValueError("reader must be synthetic")
        users.append({
            "id": reader["subject"], "username": name, "enabled": True,
            "email": f"{name}@example.test", "emailVerified": True,
            "firstName": "Fixture", "lastName": "Reader",
            "credentials": [{"type": "password", "value": reader["password"], "temporary": False}],
        })
    return existing


def plan_from_admitted_book(book_id, messages, read_call_id):
    """Consume server tool context only, with a matching preceding tool call."""
    import json

    if book_id not in BOOKS or not isinstance(messages, list) or len(messages) < 2:
        raise ValueError("synthetic book context missing")
    call, result = messages[-2:]
    if call.get("role") != "assistant" or result.get("role") != "tool":
        raise ValueError("synthetic book context missing")
    calls = call.get("tool_calls")
    if not isinstance(calls, list) or len(calls) != 1:
        raise ValueError("synthetic book tool call mismatch")
    function = calls[0].get("function", {})
    if (not read_call_id or calls[0].get("id") != read_call_id
            or result.get("tool_call_id") != read_call_id
            or function.get("name") != "read_owned_book"
            or json.loads(function.get("arguments", "null")) != {"book_id": book_id}):
        raise ValueError("synthetic book tool call mismatch")
    marker = BOOKS[book_id]
    # Even a syntactically valid turn must not carry the other reader's marker.
    peer_marker = next(value for key, value in BOOKS.items() if key != book_id)
    if peer_marker in json.dumps(messages, ensure_ascii=False):
        raise ValueError("foreign synthetic book marker")
    if any(marker in json.dumps(message, ensure_ascii=False) for message in messages[:-1]):
        raise ValueError("synthetic book marker must originate in a tool result")
    if json.loads(result.get("content", "null")) != {"book_id": book_id, "marker": marker}:
        raise ValueError("synthetic book context mismatch")
    return {"book_id": book_id, "proposal": {"reading_plan": f"Read one chapter from {marker}."}}
