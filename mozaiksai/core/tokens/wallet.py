from __future__ import annotations

"""Provider-neutral token wallet accounting.

This module owns runtime token balances and append-only wallet entries. It does
not know about payment providers, checkout sessions, invoices, or hosted-product
pricing. Payment systems and generated app modules call this primitive after
their own business checks succeed.
"""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from logs.logging_config import get_core_logger
from mozaiksai.core.core_config import get_mongo_client
from mozaiksai.core.data.persistence.namespaces import SYSTEM_DATABASE, RuntimeCollections
from mozaiksai.core.multitenant import coalesce_app_id
from mozaiksai.core.runtime.app.subscriptions_loader import (
    SubscriptionsConfig,
    TokenAllowanceDef,
    TokenWalletDef,
)
from mozaiksai.core.tokens.plan_resolution import WalletPlanResolution

logger = get_core_logger("token_wallet")

BALANCES_COLLECTION = RuntimeCollections.RUNTIME_TOKEN_WALLET_BALANCES
ENTRIES_COLLECTION = RuntimeCollections.RUNTIME_TOKEN_WALLET_ENTRIES

TokenWalletOperation = Literal[
    "allocation",
    "credit",
    "refund",
    "adjustment_credit",
    "usage_debit",
    "debit",
    "adjustment_debit",
]
TokenWalletStatus = Literal["pending", "applied", "rejected"]

_CREDIT_OPERATIONS = {"allocation", "credit", "refund", "adjustment_credit"}
_DEBIT_OPERATIONS = {"usage_debit", "debit", "adjustment_debit"}

# Bounded attempts to take ownership of a movement's reservation. Every losing
# attempt observes a strictly changed reservation — inserted, adopted, or
# finalized — so contention resolves in a couple of rounds or is not
# contention at all.
_RESERVATION_ATTEMPTS = 5

# Attempts to take what a balance holds for one usage charge. A lost swap means
# another movement committed on this balance, so contention ends as the balance
# runs out; the bound only stops a pathological loop.
_SETTLEMENT_ATTEMPTS = 64


class TokenWalletAllowanceAttributionError(ValueError):
    """A period's earlier allowance cannot be attributed to one product.

    An allocation recorded without a product, in a wallet several products now
    grant, whose plan is in more than one of those catalogs or in none. Counting
    it for one product could deny or duplicate another product's allowance, so
    the grant is refused until the entry's ``metadata.product_id`` is set.
    """


class TokenWalletReservationUnavailable(RuntimeError):
    """The durable reservation for a movement could not be acquired.

    Reported instead of moving the balance. A credit recorded without the
    entry that explains it is worse than a credit that has to be retried.
    """

    def __init__(self, *, entry_id: str) -> None:
        self.entry_id = entry_id
        super().__init__(
            f"token wallet reservation could not be acquired for entry {entry_id!r}"
        )


# Rejection reason for a movement refused because a newer revision of the same
# entitlement subject has already committed.
STALE_SUBJECT_REVISION_REASON = "stale_subject_revision"

# Sub-document on the balance holding the highest revision committed per
# entitlement subject. Nested under one key so the balance keeps exactly one
# ordering surface no matter how many subjects share a wallet scope.
_SUBJECT_REVISIONS_FIELD = "subject_revisions"


# Sub-document on the balance holding what each partly funded usage charge took.
# It is written by the same update that moves the balance, so an interrupted
# charge can still be finalized with the amount that really moved.
_PARTIAL_SETTLEMENTS_FIELD = "partial_settlements"

# Sub-document on the balance holding the highest subscription allowance already
# granted per product, wallet, cadence and period. A plan change inside a period
# tops the balance up to the new plan's allowance instead of granting it again,
# so moving between plans in one month never adds the allowances together.
_ALLOWANCE_LEVELS_FIELD = "allowance_levels"

# Sub-document on the balance listing, per allowance period, the entries that
# raised its level. Written by the same update, so a grant interrupted before
# its entry was marked applied can be found by id instead of by a scan.
_ALLOWANCE_LEVEL_ENTRIES_FIELD = "allowance_level_entries"

# Rejection reason for an allowance grant whose observed level changed before it
# committed. It is never persisted: the grant re-reads the level and retries.
ALLOWANCE_LEVEL_MOVED_REASON = "allowance_level_moved"

# Re-reads of a period's level that may find it unchanged before a grant gives
# up. A lost attempt normally finds the level risen, which does not count.
_ALLOWANCE_LEVEL_ATTEMPTS = 8


@dataclass(frozen=True)
class _AllowanceLevel:
    """Compare-and-set of one period's allowance level, applied with the credit."""

    key: str
    observed: int | None
    target: int

    @property
    def path(self) -> str:
        return f"{_ALLOWANCE_LEVELS_FIELD}.{self.key}"

    @property
    def entries_path(self) -> str:
        return f"{_ALLOWANCE_LEVEL_ENTRIES_FIELD}.{self.key}"


def _allowance_level_key(
    *, product_id: str | None, wallet_id: str, cadence: str, period_key: str
) -> str:
    """Field name for one allowance period, safe to use as a Mongo key."""
    identity = f"{product_id or ''}|{wallet_id}|{cadence}|{period_key}"
    return hashlib.sha256(identity.encode()).hexdigest()[:32]


def _allowance_level_value(balance: Mapping[str, Any] | None, key: str) -> int | None:
    value = ((balance or {}).get(_ALLOWANCE_LEVELS_FIELD) or {}).get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _subject_revision_path(subject_key: str | None) -> str | None:
    """Dotted path holding one subject's committed revision, or None.

    The key is sanitized to hex-safe characters because it becomes a Mongo
    field name: a dot would silently create nesting and a `$` would be
    rejected, so an opaque caller identity must never reach the path raw.
    """
    key = str(subject_key or "").strip()
    if not key:
        return None
    safe = "".join(char for char in key if char.isalnum() or char in "_-")
    if not safe:
        return None
    return f"{_SUBJECT_REVISIONS_FIELD}.{safe}"


def _subject_revision_is_stale(
    balance: dict[str, Any] | None,
    revision_path: str | None,
    subject_revision: int | None,
) -> bool:
    """Did this balance already commit a strictly newer revision?"""
    if balance is None or revision_path is None or subject_revision is None:
        return False
    committed = (balance.get(_SUBJECT_REVISIONS_FIELD) or {}).get(
        revision_path.split(".", 1)[-1]
    )
    return isinstance(committed, int) and committed > subject_revision


_FORBIDDEN_METADATA_KEY_FRAGMENTS = (
    "secret",
    "password",
    "credential",
    "authorization",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "private_key",
)
_FORBIDDEN_VALUE_MARKERS = (
    "-----BEGIN",
    "ghp_",
    "github_pat_",
    "sk-",
    "xoxb-",
    "xoxp-",
)


@dataclass(frozen=True)
class TokenWalletScope:
    app_id: str
    wallet_id: str
    scope_type: Literal["user", "tenant", "app"]
    scope_id: str
    user_id: str | None = None
    tenant_id: str | None = None

    @property
    def balance_id(self) -> str:
        return f"{self.app_id}:{self.wallet_id}:{self.scope_type}:{self.scope_id}"


@dataclass(frozen=True)
class TokenWalletEntryResult:
    status: TokenWalletStatus
    entry: dict[str, Any]
    balance: dict[str, Any]


def _now() -> datetime:
    return datetime.now(UTC)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _positive_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()  # type: ignore[no-any-return]
    text = _text(value)
    return text or None


def _forbidden_metadata_path(payload: Any, *, path: str = "") -> str | None:
    if isinstance(payload, dict):
        for raw_key, value in payload.items():
            key = str(raw_key)
            normalized = key.strip().lower()
            key_path = f"{path}.{key}" if path else key
            if any(fragment in normalized for fragment in _FORBIDDEN_METADATA_KEY_FRAGMENTS):
                return key_path
            nested = _forbidden_metadata_path(value, path=key_path)
            if nested:
                return nested
    elif isinstance(payload, list):
        for idx, value in enumerate(payload):
            item_path = f"{path}[{idx}]" if path else f"[{idx}]"
            nested = _forbidden_metadata_path(value, path=item_path)
            if nested:
                return nested
    else:
        text = str(payload or "")
        if any(marker in text for marker in _FORBIDDEN_VALUE_MARKERS):
            return path or "value"
    return None


def _safe_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    value = dict(metadata or {})
    forbidden = _forbidden_metadata_path(value)
    if forbidden:
        raise ValueError(f"token wallet metadata must not contain secret-shaped data: {forbidden}")
    return value


def _usage_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Keep a secret-shaped value out of the ledger without losing the charge.

    Names the app chose reach this metadata: an agent called ``task-planner``
    contains the ``sk-`` marker.
    """
    return {
        key: "[redacted]" if _forbidden_metadata_path({key: value}) else value
        for key, value in metadata.items()
    }


def _scope_for(
    *,
    app_id: str,
    wallet_id: str,
    user_id: str | None = None,
    tenant_id: str | None = None,
    preferred_scope: Literal["user", "tenant"] | None = None,
) -> TokenWalletScope:
    resolved_app_id = _text(coalesce_app_id(app_id=app_id))
    resolved_wallet_id = _text(wallet_id) or "ai_tokens"
    resolved_user_id = _text(user_id) or None
    resolved_tenant_id = _text(tenant_id) or None
    if not resolved_app_id:
        raise ValueError("app_id is required")
    if not resolved_wallet_id:
        raise ValueError("wallet_id is required")

    if preferred_scope == "tenant" and resolved_tenant_id:
        return TokenWalletScope(
            app_id=resolved_app_id,
            wallet_id=resolved_wallet_id,
            scope_type="tenant",
            scope_id=resolved_tenant_id,
            user_id=resolved_user_id,
            tenant_id=resolved_tenant_id,
        )
    if preferred_scope == "user" and resolved_user_id:
        return TokenWalletScope(
            app_id=resolved_app_id,
            wallet_id=resolved_wallet_id,
            scope_type="user",
            scope_id=resolved_user_id,
            user_id=resolved_user_id,
            tenant_id=resolved_tenant_id,
        )
    if resolved_tenant_id:
        return TokenWalletScope(
            app_id=resolved_app_id,
            wallet_id=resolved_wallet_id,
            scope_type="tenant",
            scope_id=resolved_tenant_id,
            user_id=resolved_user_id,
            tenant_id=resolved_tenant_id,
        )
    if resolved_user_id:
        return TokenWalletScope(
            app_id=resolved_app_id,
            wallet_id=resolved_wallet_id,
            scope_type="user",
            scope_id=resolved_user_id,
            user_id=resolved_user_id,
            tenant_id=resolved_tenant_id,
        )
    return TokenWalletScope(
        app_id=resolved_app_id,
        wallet_id=resolved_wallet_id,
        scope_type="app",
        scope_id="app",
        user_id=None,
        tenant_id=None,
    )


def _entry_id(scope: TokenWalletScope, idempotency_key: str) -> str:
    digest = hashlib.sha256(f"{scope.balance_id}:{idempotency_key}".encode()).hexdigest()
    return f"token_wallet_entry:{digest}"


def _observed_reservation_predicate(existing: Mapping[str, Any]) -> dict[str, Any]:
    """Compare-and-swap against exactly what was observed, absence included.

    An entry written before reservations were tracked carries neither field.
    Reading a missing field as Python `None` or `0` and then querying for that
    value is not the same question: Mongo matches `{"field": 0}` only against a
    stored zero, so the swap would never match the very record it is trying to
    take over — and a movement whose balance already committed would become
    unrecoverable. Absence is a state, so it is compared as one.
    """
    predicate: dict[str, Any] = {}
    for field in ("reservation_owner", "reservation_generation"):
        predicate[field] = (
            existing[field] if field in existing else {"$exists": False}
        )
    return predicate


def _idempotency_conflict(existing: dict[str, Any], requested: dict[str, Any]) -> bool:
    for key in ("balance_id", "operation", "direction", "amount", "signed_amount"):
        if existing.get(key) != requested.get(key):
            return True
    return False


def _empty_balance(scope: TokenWalletScope) -> dict[str, Any]:
    return {
        "_id": scope.balance_id,
        "app_id": scope.app_id,
        "wallet_id": scope.wallet_id,
        "scope_type": scope.scope_type,
        "scope_id": scope.scope_id,
        "user_id": scope.user_id,
        "tenant_id": scope.tenant_id,
        "balance": 0,
        "total_allocated": 0,
        "total_credited": 0,
        "total_spent": 0,
        "total_refunded": 0,
        "entry_count": 0,
        "updated_at": None,
        "created_at": None,
    }


def public_balance(balance: dict[str, Any] | None, scope: TokenWalletScope | None = None) -> dict[str, Any]:
    data = dict(balance or (_empty_balance(scope) if scope else {}))
    data.pop("applied_entry_ids", None)
    # Internal ordering state, never part of the public balance surface.
    data.pop(_SUBJECT_REVISIONS_FIELD, None)
    data.pop(_PARTIAL_SETTLEMENTS_FIELD, None)
    data.pop(_ALLOWANCE_LEVELS_FIELD, None)
    data.pop(_ALLOWANCE_LEVEL_ENTRIES_FIELD, None)
    for key in ("balance", "total_allocated", "total_credited", "total_spent", "total_refunded", "entry_count"):
        data[key] = _positive_int(data.get(key))
    if "_id" in data:
        data["balance_id"] = data.pop("_id")
    for key in ("created_at", "updated_at"):
        if key in data:
            data[key] = _iso(data.get(key))
    return data


def public_entry(entry: dict[str, Any]) -> dict[str, Any]:
    data = dict(entry or {})
    # Internal reservation bookkeeping, never part of the public entry surface.
    data.pop("reservation_owner", None)
    data.pop("reservation_generation", None)
    if "_id" in data:
        data["entry_id"] = data.pop("_id")
    for key in ("created_at", "updated_at", "applied_at", "rejected_at"):
        if key in data:
            data[key] = _iso(data.get(key))
    return data


class TokenWalletLedger:
    """Append-only token wallet ledger with balance projection."""

    def __init__(self, *, database: Any | None = None) -> None:
        self._database = database
        self._indexes_ready = False

    async def _db(self) -> Any:
        if self._database is not None:
            return self._database
        client = get_mongo_client()
        return client[SYSTEM_DATABASE]

    async def _collections(self) -> tuple[Any, Any]:
        db = await self._db()
        balances = db[BALANCES_COLLECTION]
        entries = db[ENTRIES_COLLECTION]
        if not self._indexes_ready:
            try:
                await entries.create_index("idempotency_key", name="token_wallet_idempotency")
                await entries.create_index(
                    [("app_id", 1), ("wallet_id", 1), ("scope_type", 1), ("scope_id", 1), ("created_at", -1)],
                    name="token_wallet_entries_scope_time",
                )
                await balances.create_index(
                    [("app_id", 1), ("wallet_id", 1), ("scope_type", 1), ("scope_id", 1)],
                    name="token_wallet_balance_scope",
                )
            except Exception as exc:
                logger.debug("token wallet index ensure skipped: %s", exc)
            self._indexes_ready = True
        return balances, entries

    async def _acquire_entry_reservation(
        self,
        entries: Any,
        *,
        entry_id: str,
        entry: dict[str, Any],
        reservation_owner: str,
        now: datetime,
    ) -> dict[str, Any] | None:
        """Take positive ownership of this movement's durable reservation.

        Returns None once this invocation owns a pending reservation, or the
        existing terminal entry when the movement already settled. It never
        returns "nothing happened": the caller may only touch the balance after
        a None, so there is no path where a balance moves under a reservation
        somebody else holds — or under none at all.

        Each attempt re-reads before acting, because every observation here can
        be invalidated the instant after it is made. A pending reservation may
        be deleted by the attempt that made it, adopted by a newer entitled
        revision, or finalized. So adoption is a compare-and-swap on the exact
        observed owner AND generation, and a lost swap is not a failure — it
        means the world moved, so look again and answer the new state. The
        generation is what makes an owner that is handed back and forth still
        distinguishable.

        Attempts are bounded. Contention that will not settle is an operational
        outcome, not a licence to write anyway.
        """
        for _attempt in range(_RESERVATION_ATTEMPTS):
            existing = await entries.find_one({"_id": entry_id})
            if existing is None:
                try:
                    await entries.insert_one(entry)
                    return None
                except DuplicateKeyError:
                    # Someone reserved between the read and the insert.
                    continue

            if _idempotency_conflict(existing, entry):
                raise ValueError(
                    "idempotency_key was reused with different token wallet entry data"
                )

            status = existing.get("status")
            if status in {"applied", "rejected"}:
                return dict(existing)

            if status != "pending":
                continue

            adopted = await entries.find_one_and_update(
                {
                    "_id": entry_id,
                    "status": "pending",
                    **_observed_reservation_predicate(existing),
                },
                {
                    "$set": {
                        "reservation_owner": reservation_owner,
                        "updated_at": now,
                    },
                    "$inc": {"reservation_generation": 1},
                },
                return_document=ReturnDocument.AFTER,
            )
            if adopted is not None:
                return None

        raise TokenWalletReservationUnavailable(entry_id=entry_id)

    async def record_entry(
        self,
        *,
        app_id: str,
        wallet_id: str = "ai_tokens",
        amount: int,
        operation: TokenWalletOperation,
        idempotency_key: str,
        user_id: str | None = None,
        tenant_id: str | None = None,
        preferred_scope: Literal["user", "tenant"] | None = None,
        source: str = "runtime",
        reason: str | None = None,
        metadata: dict[str, Any] | None = None,
        allow_negative_balance: bool = False,
        usage_event_id: str | None = None,
        subject_key: str | None = None,
        subject_revision: int | None = None,
        settle_available: bool = False,
        allowance_level: _AllowanceLevel | None = None,
    ) -> TokenWalletEntryResult:
        """Record one idempotent wallet movement.

        ``settle_available`` lets a debit larger than the balance take what the
        balance still holds. The entry keeps the requested ``amount`` and
        reports what was taken as ``settled_amount``.

        ``subject_key`` / ``subject_revision`` are an optional ordering fence.
        When both are supplied, the movement commits only while this revision
        is the newest one seen for that subject, and the check happens inside
        the same single-document update that changes the balance — so a
        revision that lost the race cannot mint anything, even if it was
        already mid-flight when the newer one committed. The ledger never
        interprets ``subject_key``; it is an opaque identity owned by whatever
        ordering authority the caller uses. Omit both for unordered movements
        (the default), which behave exactly as before.

        ``allowance_level`` commits only while the period's allowance level is
        still the one observed, and raises it to ``target`` in the same update.
        A level that moved is reported as rejected with
        ``ALLOWANCE_LEVEL_MOVED_REASON`` and leaves no entry behind.
        """
        if operation not in _CREDIT_OPERATIONS and operation not in _DEBIT_OPERATIONS:
            raise ValueError(f"unsupported token wallet operation: {operation}")
        if allowance_level is not None and operation != "allocation":
            raise ValueError("allowance_level applies only to allocations")
        resolved_amount = _positive_int(amount)
        if resolved_amount <= 0:
            raise ValueError("amount must be greater than zero")
        idempotency_value = _text(idempotency_key)
        if not idempotency_value:
            raise ValueError("idempotency_key is required")

        direction = "credit" if operation in _CREDIT_OPERATIONS else "debit"
        signed_amount = resolved_amount if direction == "credit" else -resolved_amount
        scope = _scope_for(
            app_id=app_id,
            wallet_id=wallet_id,
            user_id=user_id,
            tenant_id=tenant_id,
            preferred_scope=preferred_scope,
        )
        entry_id = _entry_id(scope, idempotency_value)
        reservation_owner = f"rsv_{uuid4().hex}"
        now = _now()
        balance_seed = {
            "_id": scope.balance_id,
            "app_id": scope.app_id,
            "wallet_id": scope.wallet_id,
            "scope_type": scope.scope_type,
            "scope_id": scope.scope_id,
            "user_id": scope.user_id,
            "tenant_id": scope.tenant_id,
            "created_at": now,
        }
        entry = {
            "_id": entry_id,
            "entry_id": entry_id,
            "idempotency_key": idempotency_value,
            "balance_id": scope.balance_id,
            "app_id": scope.app_id,
            "wallet_id": scope.wallet_id,
            "scope_type": scope.scope_type,
            "scope_id": scope.scope_id,
            "user_id": scope.user_id,
            "tenant_id": scope.tenant_id,
            "operation": operation,
            "direction": direction,
            "amount": resolved_amount,
            "signed_amount": signed_amount,
            "status": "pending",
            # Who currently owns this reservation. A stale attempt may only
            # clean up a reservation it still owns; if a newer valid revision
            # has adopted it, ownership has moved and the stale cleanup must
            # not touch it.
            "reservation_owner": reservation_owner,
            "reservation_generation": 0,
            "source": _text(source) or "runtime",
            "reason": _text(reason) or None,
            "metadata": _safe_metadata(metadata),
            "usage_event_id": _text(usage_event_id) or None,
            "created_at": now,
            "updated_at": now,
        }

        balances, entries = await self._collections()
        # No balance may move without this invocation positively owning the
        # durable reservation that represents the movement. "I looked and
        # something was there" is not ownership: the reservation may be
        # deleted, adopted, or finalized between the read and the write.
        acquired = await self._acquire_entry_reservation(
            entries,
            entry_id=entry_id,
            entry=entry,
            reservation_owner=reservation_owner,
            now=now,
        )
        if acquired is not None:
            balance_doc = await balances.find_one({"_id": scope.balance_id})
            return TokenWalletEntryResult(
                status=str(acquired.get("status") or "applied"),  # type: ignore[arg-type]
                entry=public_entry(acquired),
                balance=public_balance(balance_doc, scope),
            )

        update_filter: dict[str, Any] = {
            "_id": scope.balance_id,
            "applied_entry_ids": {"$ne": entry_id},
        }
        if direction == "debit" and not allow_negative_balance:
            update_filter["balance"] = {"$gte": resolved_amount}

        revision_path = _subject_revision_path(subject_key)
        fenced = revision_path is not None and subject_revision is not None
        if revision_path is not None and subject_revision is not None:
            # The ordering predicate rides in the SAME filter as the balance
            # mutation, so "am I still current?" and "apply the movement" are
            # one atomic act. Checking the subject's revision separately and
            # then writing would leave a window for a newer revision to commit
            # in between — which is exactly the stale-allowance race.
            update_filter["$or"] = [
                {revision_path: {"$exists": False}},
                {revision_path: None},
                {revision_path: {"$lte": subject_revision}},
            ]

        inc: dict[str, int] = {
            "balance": signed_amount,
            "entry_count": 1,
        }
        if operation == "allocation":
            inc["total_allocated"] = resolved_amount
        elif operation == "refund":
            inc["total_refunded"] = resolved_amount
        elif direction == "credit":
            inc["total_credited"] = resolved_amount
        else:
            inc["total_spent"] = resolved_amount

        update_document: dict[str, Any] = {
            "$setOnInsert": balance_seed,
            "$set": {
                "updated_at": now,
            },
            "$inc": inc,
            "$addToSet": {"applied_entry_ids": entry_id},
        }
        if fenced:
            update_document["$max"] = {revision_path: subject_revision}
        if allowance_level is not None:
            # The level read before this grant must still hold when the balance
            # moves; a None match also covers a period with no level yet.
            update_filter[allowance_level.path] = allowance_level.observed
            update_document["$set"][allowance_level.path] = allowance_level.target
            update_document["$addToSet"][allowance_level.entries_path] = entry_id

        # Usage on a wallet that may go negative is owed even when nothing was
        # ever credited to it.
        upsert = direction == "credit" or (
            operation == "usage_debit" and allow_negative_balance
        )
        try:
            balance_doc = await balances.find_one_and_update(
                update_filter,
                update_document,
                upsert=upsert,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            # The deterministic _id collides: either this entry is already
            # applied, which is classified below, or another movement created
            # the balance first and this one now applies to it.
            balance_doc = await balances.find_one_and_update(
                update_filter,
                update_document,
                return_document=ReturnDocument.AFTER,
            )
        if balance_doc is None and settle_available and direction == "debit":
            balance_doc = await self._settle_available(
                balances,
                update_filter,
                entry_id=entry_id,
                amount=resolved_amount,
            )

        if balance_doc is None:
            current_balance = await balances.find_one({"_id": scope.balance_id})
            if current_balance and entry_id in set(current_balance.get("applied_entry_ids") or []):
                applied_entry = await self._mark_entry_applied(
                    entries, entry_id, current_balance, entry=entry
                )
                return TokenWalletEntryResult(
                    status="applied",
                    entry=public_entry(applied_entry),
                    balance=public_balance(current_balance, scope),
                )
            if fenced and _subject_revision_is_stale(
                current_balance, revision_path, subject_revision
            ):
                # A stale movement must leave no trace under the identity that
                # a SUCCESSFUL allocation owns. That identity is plan- and
                # period-scoped, so persisting a rejection here would block the
                # allocation a later valid revision of the same plan and period
                # is entitled to make — the stale attempt would permanently
                # deny a legitimate one. Roll back the reservation we made and
                # report the refusal without recording it.
                await entries.delete_one(
                    {
                        "_id": entry_id,
                        "status": "pending",
                        "reservation_owner": reservation_owner,
                    }
                )
                stale_entry = {
                    **entry,
                    "status": "rejected",
                    "rejection_reason": STALE_SUBJECT_REVISION_REASON,
                }
                return TokenWalletEntryResult(
                    status="rejected",
                    entry=public_entry(stale_entry),
                    balance=public_balance(current_balance, scope),
                )
            if allowance_level is not None and (
                _allowance_level_value(current_balance, allowance_level.key)
                != allowance_level.observed
            ):
                # Another grant for this period committed first. This entry's
                # amount was computed from the old level, so it must not stay
                # behind under its key; the caller re-reads and retries.
                await entries.delete_one(
                    {
                        "_id": entry_id,
                        "status": "pending",
                        "reservation_owner": reservation_owner,
                    }
                )
                moved_entry = {
                    **entry,
                    "status": "rejected",
                    "rejection_reason": ALLOWANCE_LEVEL_MOVED_REASON,
                }
                return TokenWalletEntryResult(
                    status="rejected",
                    entry=public_entry(moved_entry),
                    balance=public_balance(current_balance, scope),
                )
            rejected_entry = await self._mark_entry_rejected(
                entries,
                entry_id,
                current_balance,
                reason="insufficient_balance",
            )
            return TokenWalletEntryResult(
                status="rejected",
                entry=public_entry(rejected_entry),
                balance=public_balance(current_balance, scope),
            )

        applied_entry = await self._mark_entry_applied(
            entries, entry_id, balance_doc, entry=entry
        )
        return TokenWalletEntryResult(
            status="applied",
            entry=public_entry(applied_entry),
            balance=public_balance(balance_doc, scope),
        )

    async def _settle_available(
        self,
        balances: Any,
        update_filter: dict[str, Any],
        *,
        entry_id: str,
        amount: int,
    ) -> dict[str, Any] | None:
        """Take what the balance holds, or None when it holds nothing.

        Each attempt swaps against the exact balance it read, so a concurrent
        credit or debit makes it look again instead of taking a stale amount.
        """
        for _attempt in range(_SETTLEMENT_ATTEMPTS):
            current = await balances.find_one({"_id": update_filter["_id"]}) or {}
            available = int(current.get("balance") or 0)
            if available <= 0 or entry_id in set(current.get("applied_entry_ids") or []):
                return None
            charged = min(available, amount)
            settled = await balances.find_one_and_update(
                {**update_filter, "balance": available},
                {
                    "$set": {
                        "updated_at": _now(),
                        f"{_PARTIAL_SETTLEMENTS_FIELD}.{entry_id}": charged,
                    },
                    "$inc": {"balance": -charged, "total_spent": charged, "entry_count": 1},
                    "$addToSet": {"applied_entry_ids": entry_id},
                },
                return_document=ReturnDocument.AFTER,
            )
            if settled is not None:
                return dict(settled)
        logger.error(
            "token usage could not take the remaining balance: balance_id=%s entry_id=%s",
            update_filter["_id"], entry_id,
        )
        return None

    async def _mark_entry_applied(
        self,
        entries: Any,
        entry_id: str,
        balance: dict[str, Any],
        *,
        entry: dict[str, Any],
    ) -> dict[str, Any]:
        """Finalize the entry that explains a balance the wallet already moved.

        The write is an upsert on the movement's own facts. Reaching here means
        the balance counts this entry, so the entry must exist and must say so
        — an `applied` result whose entry document is absent would report a
        credit with no wallet or amount behind it. The reservation this
        invocation owns cannot ordinarily be removed underneath it, but the
        postcondition does not depend on that being true: if the document is
        gone, it is restored rather than papered over with an empty lookup.
        """
        now = _now()
        seed = {key: value for key, value in entry.items() if key != "_id"}
        for key in ("status", "updated_at"):
            seed.pop(key, None)
        settled_amount = (balance.get(_PARTIAL_SETTLEMENTS_FIELD) or {}).get(entry_id)
        await entries.update_one(
            {"_id": entry_id},
            {
                "$set": {
                    "status": "applied",
                    "balance_after": int(balance.get("balance") or 0),
                    "applied_at": now,
                    "updated_at": now,
                    **({} if settled_amount is None else {"settled_amount": settled_amount}),
                },
                "$setOnInsert": seed,
            },
            upsert=True,
        )
        applied = await entries.find_one({"_id": entry_id}, {"_id": 0})
        if not applied:
            raise TokenWalletReservationUnavailable(entry_id=entry_id)
        return dict(applied)

    async def _mark_entry_rejected(
        self,
        entries: Any,
        entry_id: str,
        balance: dict[str, Any] | None,
        *,
        reason: str,
    ) -> dict[str, Any]:
        now = _now()
        await entries.update_one(
            {"_id": entry_id},
            {
                "$set": {
                    "status": "rejected",
                    "rejection_reason": reason,
                    "balance_after": int((balance or {}).get("balance") or 0),
                    "rejected_at": now,
                    "updated_at": now,
                }
            },
        )
        return await entries.find_one({"_id": entry_id}, {"_id": 0}) or {}

    async def credit(
        self,
        *,
        app_id: str,
        wallet_id: str = "ai_tokens",
        amount: int,
        idempotency_key: str,
        user_id: str | None = None,
        tenant_id: str | None = None,
        preferred_scope: Literal["user", "tenant"] | None = None,
        source: str = "credit",
        reason: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> TokenWalletEntryResult:
        return await self.record_entry(
            app_id=app_id,
            wallet_id=wallet_id,
            amount=amount,
            operation="credit",
            idempotency_key=idempotency_key,
            user_id=user_id,
            tenant_id=tenant_id,
            preferred_scope=preferred_scope,
            source=source,
            reason=reason,
            metadata=metadata,
        )

    async def debit(
        self,
        *,
        app_id: str,
        wallet_id: str = "ai_tokens",
        amount: int,
        idempotency_key: str,
        user_id: str | None = None,
        tenant_id: str | None = None,
        preferred_scope: Literal["user", "tenant"] | None = None,
        source: str = "debit",
        reason: str | None = None,
        metadata: dict[str, Any] | None = None,
        allow_negative_balance: bool = False,
        usage_event_id: str | None = None,
        settle_available: bool = False,
    ) -> TokenWalletEntryResult:
        return await self.record_entry(
            app_id=app_id,
            wallet_id=wallet_id,
            amount=amount,
            operation="usage_debit" if usage_event_id else "debit",
            idempotency_key=idempotency_key,
            user_id=user_id,
            tenant_id=tenant_id,
            preferred_scope=preferred_scope,
            source=source,
            reason=reason,
            metadata=metadata,
            allow_negative_balance=allow_negative_balance,
            usage_event_id=usage_event_id,
            settle_available=settle_available,
        )

    async def query_balance(
        self,
        *,
        app_id: str,
        wallet_id: str = "ai_tokens",
        user_id: str | None = None,
        tenant_id: str | None = None,
        preferred_scope: Literal["user", "tenant"] | None = None,
    ) -> dict[str, Any]:
        scope = _scope_for(
            app_id=app_id,
            wallet_id=wallet_id,
            user_id=user_id,
            tenant_id=tenant_id,
            preferred_scope=preferred_scope,
        )
        balances, _entries = await self._collections()
        return public_balance(await balances.find_one({"_id": scope.balance_id}), scope)

    async def find_applied_credit(
        self,
        *,
        app_id: str,
        wallet_id: str,
        amount: int,
        idempotency_key: str,
        user_id: str | None = None,
        tenant_id: str | None = None,
        preferred_scope: Literal["user", "tenant"] | None = None,
        source: str,
        reason: str,
        metadata: dict[str, Any],
    ) -> TokenWalletEntryResult | None:
        """Read proof of an existing credit without reserving or moving tokens.

        The terminal entry and the balance's applied-entry set must agree on
        the deterministic movement and its full scope. A pending entry, or an
        applied entry absent from the balance, cannot prove a committed credit.
        """
        scope = _scope_for(
            app_id=app_id,
            wallet_id=wallet_id,
            user_id=user_id,
            tenant_id=tenant_id,
            preferred_scope=preferred_scope,
        )
        entry_id = _entry_id(scope, _text(idempotency_key))
        balances, entries = await self._collections()
        entry = await entries.find_one({"_id": entry_id})
        if entry is None:
            return None
        expected = {
            "entry_id": entry_id,
            "idempotency_key": _text(idempotency_key),
            "balance_id": scope.balance_id,
            "app_id": scope.app_id,
            "wallet_id": scope.wallet_id,
            "scope_type": scope.scope_type,
            "scope_id": scope.scope_id,
            "user_id": scope.user_id,
            "tenant_id": scope.tenant_id,
            "operation": "credit",
            "direction": "credit",
            "amount": amount,
            "signed_amount": amount,
            "status": "applied",
            "source": _text(source),
            "reason": _text(reason),
            "metadata": _safe_metadata(metadata),
        }
        if (
            entry.get("_id") != entry_id
            or any(entry.get(key) != value for key, value in expected.items())
            or entry.get("applied_at") is None
        ):
            return None
        balance = await balances.find_one({"_id": scope.balance_id})
        if balance is None or entry_id not in (balance.get("applied_entry_ids") or []):
            return None
        for key, value in (
            ("app_id", scope.app_id),
            ("wallet_id", scope.wallet_id),
            ("scope_type", scope.scope_type),
            ("scope_id", scope.scope_id),
            ("user_id", scope.user_id),
            ("tenant_id", scope.tenant_id),
        ):
            if balance.get(key) != value:
                return None
        return TokenWalletEntryResult(
            status="applied", entry=public_entry(entry), balance=public_balance(balance, scope)
        )

    async def list_entries(
        self,
        *,
        app_id: str,
        wallet_id: str = "ai_tokens",
        user_id: str | None = None,
        tenant_id: str | None = None,
        preferred_scope: Literal["user", "tenant"] | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        scope = _scope_for(
            app_id=app_id,
            wallet_id=wallet_id,
            user_id=user_id,
            tenant_id=tenant_id,
            preferred_scope=preferred_scope,
        )
        _balances, entries = await self._collections()
        bounded_limit = max(1, min(int(limit or 1), 500))
        cursor = entries.find({"balance_id": scope.balance_id}, {"_id": 0}).sort("created_at", -1).limit(bounded_limit)
        docs = await cursor.to_list(length=bounded_limit)
        return [public_entry(doc) for doc in docs]

    async def advance_subject_revision(
        self,
        *,
        app_id: str,
        wallet_id: str = "ai_tokens",
        user_id: str | None = None,
        tenant_id: str | None = None,
        preferred_scope: Literal["user", "tenant"] | None = None,
        subject_key: str,
        subject_revision: int,
    ) -> bool:
        """Advance this subject's ordering head, moving no balance.

        A revision that legitimately credits nothing — a cancellation, a plan
        with no allowance, a return to a plan whose period allocation already
        exists — still supersedes everything older. If the head only moved when
        tokens were minted it would mean "last revision that minted", not
        "latest accepted revision", and a delayed older allowance would sail
        past it.

        Returns False when a strictly newer revision already holds the head, in
        which case nothing is written — a meaning-bearing decline, not a
        successful no-op. Equal revisions succeed so that a retry, or the
        allowance belonging to the very revision that advanced the head, is not
        fenced out by its own claim. Operational failures propagate: a caller
        must be able to tell "someone newer won" from "the write did not
        happen", because only the first means the command was overtaken.
        """
        revision_path = _subject_revision_path(subject_key)
        if revision_path is None:
            return False
        scope = _scope_for(
            app_id=app_id,
            wallet_id=wallet_id,
            user_id=user_id,
            tenant_id=tenant_id,
            preferred_scope=preferred_scope,
        )
        balances, _entries = await self._collections()
        now = _now()
        try:
            updated = await balances.find_one_and_update(
                {
                    "_id": scope.balance_id,
                    "$or": [
                        {revision_path: {"$exists": False}},
                        {revision_path: None},
                        {revision_path: {"$lte": subject_revision}},
                    ],
                },
                {
                    "$setOnInsert": {
                        "_id": scope.balance_id,
                        "app_id": scope.app_id,
                        "wallet_id": scope.wallet_id,
                        "scope_type": scope.scope_type,
                        "scope_id": scope.scope_id,
                        "user_id": scope.user_id,
                        "tenant_id": scope.tenant_id,
                        "created_at": now,
                    },
                    "$set": {"updated_at": now},
                    "$max": {revision_path: subject_revision},
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            # The balance exists but a newer revision holds the head, so the
            # filtered upsert collided on the deterministic balance id.
            return False
        return updated is not None

    async def ensure_plan_allowances(
        self,
        *,
        config: SubscriptionsConfig,
        app_id: str,
        plan_id: str | None = None,
        plan_label: str | None = None,
        product_id: str | None = None,
        token_allowances: list[TokenAllowanceDef | dict[str, Any]] | None = None,
        user_id: str | None = None,
        tenant_id: str | None = None,
        period_start: datetime | None = None,
        subject_key: str | None = None,
        subject_revision: int | None = None,
    ) -> list[TokenWalletEntryResult]:
        plan = None
        resolved_plan_id = _text(plan_id)
        resolved_plan_label = _text(plan_label)
        if token_allowances is None:
            plan = config.plan_by_id(plan_id)
            resolved_plan_id = plan.plan_id
            resolved_plan_label = plan.label
            allowances = list(plan.token_allowances)
        else:
            allowances = [
                allowance
                if isinstance(allowance, TokenAllowanceDef)
                else TokenAllowanceDef.model_validate(allowance)
                for allowance in token_allowances
            ]
            if not resolved_plan_id:
                plan = config.plan_by_id(None)
                resolved_plan_id = plan.plan_id
                resolved_plan_label = resolved_plan_label or plan.label
            elif not resolved_plan_label:
                plan = next(
                    (
                        candidate
                        for candidate in config.plans
                        if candidate.plan_id == resolved_plan_id
                    ),
                    None,
                )
                resolved_plan_label = plan.label if plan is not None else resolved_plan_id

        period = period_start or _now()
        plan_owners: dict[str, frozenset[str]] = {}
        for owning_product in config.products:
            for owned_plan in owning_product.plans:
                plan_owners[owned_plan.plan_id] = plan_owners.get(
                    owned_plan.plan_id, frozenset()
                ) | {owning_product.product_id}
        results: list[TokenWalletEntryResult] = []
        for allowance in allowances:
            if allowance.amount <= 0 or allowance.cadence == "manual":
                continue
            allowance_product_id = product_id
            shared_wallet = False
            owners: set[str] = set()
            if config.products:
                declared_products = {product.product_id for product in config.products}
                if allowance_product_id and allowance_product_id not in declared_products:
                    raise ValueError("token allowance product_id is not declared")
                owners = {
                    product.product_id
                    for product in config.products
                    if any(wallet.wallet_id == allowance.wallet_id for wallet in product.token_wallets)
                    or any(
                        item.wallet_id == allowance.wallet_id
                        for plan in product.plans
                        for item in plan.token_allowances
                    )
                }
                if owners and allowance_product_id and allowance_product_id not in owners:
                    raise ValueError("token allowance wallet belongs to a different product")
                shared_wallet = len(owners) > 1
                if shared_wallet and not allowance_product_id:
                    raise ValueError("product_id is required for a shared token wallet allowance")
            wallet = config.token_wallet_by_id(allowance.wallet_id)
            preferred_scope = wallet.scope if wallet is not None else None
            if preferred_scope == "tenant" and not tenant_id:
                continue
            if preferred_scope == "user" and not user_id:
                continue
            period_key = (
                period.strftime("%Y-%m")
                if allowance.cadence == "monthly"
                else "one_time"
            )
            # The allowance level belongs to the product that grants it. A
            # single-owner wallet's grants all belong to that owner, whether or
            # not the caller named it.
            level_product_id = allowance_product_id or (
                next(iter(owners)) if len(owners) == 1 else None
            )
            result = await self._grant_allowance_level(
                app_id=app_id,
                allowance=allowance,
                target=allowance.amount,
                level_product_id=level_product_id,
                shared_wallet=shared_wallet,
                plan_owners=plan_owners,
                period_key=period_key,
                base_key=(
                    "subscription_allowance:"
                    + (f"{allowance_product_id}:" if shared_wallet else "")
                    + f"{resolved_plan_id}:{allowance.wallet_id}:"
                    f"{allowance.cadence}:{period_key}"
                ),
                user_id=user_id,
                tenant_id=tenant_id,
                preferred_scope=preferred_scope,
                reason=allowance.label or f"{resolved_plan_label} allowance",
                metadata={
                    "plan_id": resolved_plan_id,
                    "cadence": allowance.cadence,
                    "period_key": period_key,
                    **({"product_id": product_id} if product_id else {}),
                },
                subject_key=subject_key,
                subject_revision=subject_revision,
            )
            if result is not None:
                results.append(result)
        return results

    async def _grant_allowance_level(
        self,
        *,
        app_id: str,
        allowance: TokenAllowanceDef,
        target: int,
        level_product_id: str | None,
        shared_wallet: bool,
        plan_owners: Mapping[str, frozenset[str]],
        period_key: str,
        base_key: str,
        user_id: str | None,
        tenant_id: str | None,
        preferred_scope: Literal["user", "tenant"] | None,
        reason: str,
        metadata: dict[str, Any],
        subject_key: str | None,
        subject_revision: int | None,
    ) -> TokenWalletEntryResult | None:
        """Top one period's allowance up to ``target``; None when already there.

        The first grant of a period keeps the historical idempotency key, so a
        replay of a grant made before levels existed still finds its entry. A
        later grant in the same period credits only the difference and names
        the level it started from, so each step up is its own idempotent entry
        and stepping down never credits anything.
        """
        scope = _scope_for(
            app_id=app_id,
            wallet_id=allowance.wallet_id,
            user_id=user_id,
            tenant_id=tenant_id,
            preferred_scope=preferred_scope,
        )
        level_key = _allowance_level_key(
            product_id=level_product_id,
            wallet_id=allowance.wallet_id,
            cadence=allowance.cadence,
            period_key=period_key,
        )
        balances, entries = await self._collections()
        entry_id = ""
        previous_level = -1
        stalls = 0
        # A lost attempt means another grant for this period raised the level
        # first, and the level only ever rises, to a distinct allowance each
        # time. So contention ends after at most one round per distinct
        # allowance; giving up earlier would leave an owed top-up unpaid. Only
        # a level that did not rise counts against the bound.
        while stalls < _ALLOWANCE_LEVEL_ATTEMPTS:
            balance = await balances.find_one({"_id": scope.balance_id})
            observed = _allowance_level_value(balance, level_key)
            level = observed
            if level is None:
                level = await self._granted_before_levels(
                    entries,
                    scope=scope,
                    balance=balance,
                    product_id=level_product_id,
                    shared_wallet=shared_wallet,
                    plan_owners=plan_owners,
                    cadence=allowance.cadence,
                    period_key=period_key,
                )
                if target <= level and balance is not None:
                    # Record what the period already holds, so later grants
                    # (every metered call re-checks its allowance) read the
                    # level instead of scanning the wallet's history again.
                    level_path = f"{_ALLOWANCE_LEVELS_FIELD}.{level_key}"
                    await balances.update_one(
                        {"_id": scope.balance_id, level_path: None},
                        {"$set": {level_path: level}},
                    )
            if level <= previous_level:
                stalls += 1
            previous_level = level
            if target <= level:
                return await self._settle_reached_level(
                    entries,
                    scope=scope,
                    balance=balance,
                    level_key=level_key,
                    level_product_id=level_product_id,
                    plan_id=metadata.get("plan_id"),
                    target=target,
                    metadata=metadata,
                    subject_key=subject_key,
                    subject_revision=subject_revision,
                )
            idempotency_key = base_key + (f":from:{level}" if level else "")
            entry_id = _entry_id(scope, idempotency_key)
            result = await self.record_entry(
                app_id=app_id,
                wallet_id=allowance.wallet_id,
                amount=target - level,
                operation="allocation",
                idempotency_key=idempotency_key,
                user_id=user_id,
                tenant_id=tenant_id,
                preferred_scope=preferred_scope,
                source="subscription_allowance",
                reason=reason,
                metadata={
                    **metadata,
                    **(
                        {"allowance_product_id": level_product_id}
                        if level_product_id
                        else {}
                    ),
                    "allowance_level_from": level,
                    "allowance_level_to": target,
                },
                subject_key=subject_key,
                subject_revision=subject_revision,
                allowance_level=_AllowanceLevel(
                    key=level_key, observed=observed, target=target
                ),
            )
            if (
                result.status == "rejected"
                and result.entry.get("rejection_reason") == ALLOWANCE_LEVEL_MOVED_REASON
            ):
                continue
            return result
        raise TokenWalletReservationUnavailable(entry_id=entry_id)

    async def _settle_reached_level(
        self,
        entries: Any,
        *,
        scope: TokenWalletScope,
        balance: Mapping[str, Any] | None,
        level_key: str,
        level_product_id: str | None,
        plan_id: Any,
        target: int,
        metadata: dict[str, Any],
        subject_key: str | None,
        subject_revision: int | None,
    ) -> TokenWalletEntryResult | None:
        """Answer a grant whose period already holds its allowance.

        A grant interrupted after the balance moved but before its entry was
        marked applied is finished here: the balance lists the entries that
        raised this period's level, and its applied set proves they committed,
        so they are read by id rather than found by scanning the wallet. A
        stale revision is still reported as stale, so a superseded command is
        not recorded as applied.
        """
        own: TokenWalletEntryResult | None = None
        raised_by = list(
            ((balance or {}).get(_ALLOWANCE_LEVEL_ENTRIES_FIELD) or {}).get(level_key) or []
        )
        if raised_by:
            applied = set((balance or {}).get("applied_entry_ids") or [])
            cursor = entries.find({"_id": {"$in": raised_by}, "status": "pending"})
            for entry in await cursor.to_list(length=None):
                entry_id = entry.get("_id") or entry.get("entry_id")
                if entry_id not in applied:
                    continue
                finalized = await self._mark_entry_applied(
                    entries, entry_id, dict(balance or {}), entry=entry
                )
                details = entry.get("metadata") or {}
                if (
                    details.get("plan_id") == plan_id
                    and details.get("allowance_product_id") == level_product_id
                    and details.get("allowance_level_to") == target
                ):
                    own = TokenWalletEntryResult(
                        status="applied",
                        entry=public_entry({**finalized, "_id": entry_id}),
                        balance=public_balance(dict(balance or {}), scope),
                    )
        if own is not None:
            return own
        revision_path = _subject_revision_path(subject_key)
        if _subject_revision_is_stale(
            dict(balance) if balance is not None else None, revision_path, subject_revision
        ):
            return TokenWalletEntryResult(
                status="rejected",
                entry=public_entry(
                    {
                        "balance_id": scope.balance_id,
                        "app_id": scope.app_id,
                        "wallet_id": scope.wallet_id,
                        "operation": "allocation",
                        "direction": "credit",
                        "amount": 0,
                        "source": "subscription_allowance",
                        "metadata": metadata,
                        "status": "rejected",
                        "rejection_reason": STALE_SUBJECT_REVISION_REASON,
                    }
                ),
                balance=public_balance(dict(balance or {}), scope),
            )
        return None

    async def _granted_before_levels(
        self,
        entries: Any,
        *,
        scope: TokenWalletScope,
        balance: Mapping[str, Any] | None,
        product_id: str | None,
        shared_wallet: bool,
        plan_owners: Mapping[str, frozenset[str]],
        cadence: str,
        period_key: str,
    ) -> int:
        """Allowance a period received before its level was recorded.

        Counts applied subscription allocations for the same product, cadence
        and period. Membership in the balance's applied set is the proof the
        balance moved, so an entry interrupted before it was marked applied
        still counts, and is marked applied here. An entry that names no
        product belongs to the product whose catalog alone holds its plan;
        when no single product does, the grant is refused rather than guessed.
        Runs once per period: the caller records the level it finds.
        """
        applied = set((balance or {}).get("applied_entry_ids") or [])
        if not applied:
            return 0
        cursor = entries.find(
            {
                "app_id": scope.app_id,
                "wallet_id": scope.wallet_id,
                "scope_type": scope.scope_type,
                "scope_id": scope.scope_id,
                "source": "subscription_allowance",
                "operation": "allocation",
            }
        )
        granted = 0
        for entry in await cursor.to_list(length=None):
            entry_id = entry.get("_id") or entry.get("entry_id")
            if entry_id not in applied:
                continue
            details = entry.get("metadata") or {}
            if details.get("cadence") != cadence or details.get("period_key") != period_key:
                continue
            if entry.get("status") == "pending":
                await self._mark_entry_applied(entries, entry_id, dict(balance or {}), entry=entry)
            entry_product = details.get("allowance_product_id") or details.get("product_id")
            if entry_product is None and shared_wallet:
                plan = str(details.get("plan_id") or "")
                owners = plan_owners.get(plan, frozenset())
                if len(owners) != 1:
                    raise TokenWalletAllowanceAttributionError(
                        f"allowance entry {entry_id!r} names no product and plan {plan!r} "
                        f"belongs to {len(owners)} products granting this wallet; set "
                        "its metadata.product_id before granting this period"
                    )
                entry_product = next(iter(owners))
            if entry_product is not None and entry_product != product_id:
                continue
            granted += _positive_int(entry.get("amount"))
        return granted

    async def ensure_resolved_wallet_allowances(
        self,
        *,
        config: SubscriptionsConfig,
        app_id: str,
        wallet_plans: Mapping[str, WalletPlanResolution],
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[TokenWalletEntryResult]:
        """Sync only default-plan v2 grants through the existing ledger key.

        Active paid assignments are credited by billing fulfillment from their
        stored allowance snapshots. Runtime sync must not mint next month's
        paid grant before its renewal succeeds. Both paths retain the existing
        plan/wallet/cadence/period key for compatibility.
        """
        results: list[TokenWalletEntryResult] = []
        for wallet_id, selection in wallet_plans.items():
            if (
                selection.wallet_id != wallet_id
                or selection.status != "resolved"
                or selection.grant_authority != "runtime_default"
                or not selection.product_id
                or not selection.plan_id
                or not selection.allowances
            ):
                continue
            if any(allowance.wallet_id != wallet_id for allowance in selection.allowances):
                raise ValueError("resolved wallet plan contains a different wallet allowance")
            results.extend(
                await self.ensure_plan_allowances(
                    config=config,
                    app_id=app_id,
                    plan_id=selection.plan_id,
                    plan_label=selection.plan_label,
                    product_id=selection.product_id,
                    token_allowances=list(selection.allowances),
                    user_id=user_id,
                    tenant_id=tenant_id,
                )
            )
        return results

    async def wallet_summaries_for_config(
        self,
        *,
        config: SubscriptionsConfig | None,
        app_id: str,
        user_id: str | None = None,
        tenant_id: str | None = None,
        plan_id: str | None = None,
        ensure_allowances: bool = True,
        wallet_plans: Mapping[str, WalletPlanResolution] | None = None,
    ) -> dict[str, Any]:
        if config is None or not config.effective_token_wallets:
            return {"wallets": [], "source": "none"}
        if config.products:
            resolved_wallet_plans = wallet_plans or {}
            if ensure_allowances:
                await self.ensure_resolved_wallet_allowances(
                    config=config,
                    app_id=app_id,
                    wallet_plans=resolved_wallet_plans,
                    user_id=user_id,
                    tenant_id=tenant_id,
                )
            plan = None
        else:
            resolved_wallet_plans = {}
            plan = config.plan_by_id(plan_id)
        if ensure_allowances and plan is not None:
            await self.ensure_plan_allowances(
                config=config,
                app_id=app_id,
                plan_id=plan_id,
                user_id=user_id,
                tenant_id=tenant_id,
            )
        wallets = []
        for wallet in config.effective_token_wallets:
            balance = await self.query_balance(
                app_id=app_id,
                wallet_id=wallet.wallet_id,
                user_id=user_id,
                tenant_id=tenant_id,
                preferred_scope=wallet.scope,
            )
            selection = resolved_wallet_plans.get(wallet.wallet_id)
            if selection is not None and selection.status == "resolved":
                allowances = [allowance.model_dump() for allowance in selection.allowances]
            elif plan is not None:
                allowances = [
                    allowance.model_dump()
                    for allowance in plan.token_allowances
                    if allowance.wallet_id == wallet.wallet_id
                ]
            else:
                allowances = []
            wallet_summary = {
                "wallet_id": wallet.wallet_id,
                "label": wallet.label or wallet.wallet_id,
                "unit": wallet.unit,
                "scope": wallet.scope,
                "usage_meter_id": wallet.usage_meter_id,
                "auto_debit_usage": wallet.auto_debit_usage,
                "allow_negative_balance": wallet.allow_negative_balance,
                "balance": balance,
                "plan_allowances": allowances,
            }
            if config.products:
                wallet_summary.update(
                    product_id=selection.product_id if selection else None,
                    plan_id=selection.plan_id if selection else None,
                    plan_label=selection.plan_label if selection else None,
                    plan_resolution=selection.status if selection else "unresolved",
                    allowance_source=selection.allowance_source if selection else None,
                    grant_authority=selection.grant_authority if selection else None,
                )
            wallets.append(wallet_summary)
        return {
            "wallets": wallets,
            "plan_id": plan.plan_id if plan is not None else plan_id,
            "source": "token_wallet_ledger",
        }

    async def record_usage_debit(
        self,
        payload: dict[str, Any],
        *,
        wallet: TokenWalletDef,
    ) -> TokenWalletEntryResult | None:
        """Charge usage that has already happened.

        The model call is over, so refusing the charge would not undo it: it
        would leave the balance in place to admit the next call for free. A
        call larger than the balance takes the whole balance, and the guard
        then denies further calls. The shortfall is not carried as debt.
        """
        amount = _positive_int(payload.get("total_tokens"))
        if amount <= 0:
            return None
        app_id = _text(payload.get("app_id"))
        user_id = _text(payload.get("user_id")) or None
        tenant_id = _text(payload.get("tenant_id")) or None
        event_id = _text(payload.get("event_id")) or _text(payload.get("invocation_id"))
        if not app_id or not event_id:
            return None
        return await self.debit(
            app_id=app_id,
            wallet_id=wallet.wallet_id,
            amount=amount,
            idempotency_key=f"usage:{event_id}",
            user_id=user_id,
            tenant_id=tenant_id,
            preferred_scope=wallet.scope,
            source="runtime_usage",
            reason="LLM token usage",
            metadata=_usage_metadata({
                "event_id": event_id,
                "chat_id": _text(payload.get("chat_id")) or None,
                "workspace_id": _text(payload.get("workspace_id")) or None,
                "workflow_name": _text(payload.get("workflow_name")) or None,
                "agent_name": _text(payload.get("agent_name")) or None,
                "model_name": _text(payload.get("model_name")) or None,
                "prompt_tokens": _positive_int(payload.get("prompt_tokens")),
                "completion_tokens": _positive_int(payload.get("completion_tokens")),
                "total_tokens": amount,
            }),
            allow_negative_balance=wallet.allow_negative_balance,
            usage_event_id=event_id,
            settle_available=True,
        )


_global_wallet_ledger: TokenWalletLedger | None = None


def get_token_wallet_ledger() -> TokenWalletLedger:
    global _global_wallet_ledger
    if _global_wallet_ledger is None:
        _global_wallet_ledger = TokenWalletLedger()
    return _global_wallet_ledger


__all__ = [
    "TokenWalletEntryResult",
    "TokenWalletLedger",
    "TokenWalletOperation",
    "TokenWalletScope",
    "TokenWalletStatus",
    "get_token_wallet_ledger",
    "public_balance",
    "public_entry",
]
