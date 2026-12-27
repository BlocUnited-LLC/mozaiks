"""Runtime revisions of an app's generated customer subscription contract.

Only a host that has verified the owner and accepted bundle may construct a
CustomerPlans. Readers use the installed bundle as the implementation boundary.
The default store lives with entitlement assignments, outside generated modules.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field
from pymongo.errors import DuplicateKeyError

from mozaiksai.core.core_config import get_mongo_client
from mozaiksai.core.runtime.app.entitlements import _default_database_name
from mozaiksai.core.runtime.app.subscriptions_loader import PlanDef, SubscriptionsConfig
from mozaiksai.core.runtime.persistence.app_data import collection_name_for_alias

Data = dict[str, Any]
CatalogSource = Callable[[str], Awaitable[Data | None]]


class CatalogPublisher(Protocol):
    """Host port. Sync must be idempotent and verify the seller and accepted build."""

    async def preview(self, *, scope: Data, previous: Data, proposed: Data, replacements: Data) -> Data: ...

    async def sync(
        self, *, scope: Data, previous: Data, proposed: Data, replacements: Data, revision: int,
        transition: bool, preview: Data, idempotency_key: str,
    ) -> Data: ...


class _Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["save", "preview", "publish", "discard", "rollback"]
    version: int = Field(ge=0)
    plans: list[PlanDef] | None = Field(default=None, min_length=1, max_length=64)
    replacements: dict[str, str] = Field(default_factory=dict)
    revision: int | None = None
    transition: bool = False
    confirm_transition: bool = False
    preview_id: str | None = None


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _collection() -> Any:
    return get_mongo_client()[_default_database_name()]["CustomerPlanCatalogs"]


def _index(config: Data) -> dict[str, Data]:
    return {plan["plan_id"]: plan for plan in config["plans"]}


def _features(config: Data) -> set[str]:
    return {cap for plan in config["plans"] for cap in plan["capabilities"]}


def _mutable(config: Data) -> set[str]:
    # Only selections compiled from the approved module inventory can move.
    # Auth, managed facades, canonical reads, workflow starts and custom gates
    # are not newly exposed through this editor.
    return {cap for cap in _features(config) if cap.startswith("feature.module.") and cap.count(".") == 3}


def _protected_terms(plan: Data, mutable: set[str]) -> tuple[set[str], list[Any], list[Any]]:
    return (
        set(plan.get("capabilities", [])) - mutable,
        plan.get("usage_limits", []),
        plan.get("token_allowances", []),
    )


def _compatible(seed: Data, live: Data) -> bool:
    immutable = set(seed) - {"plans", "pricing_catalog", "label"}
    if any(seed[key] != live.get(key) for key in immutable) or _features(seed) != _features(live):
        return False
    # A replacement build may preserve prices and editable feature moves,
    # but must still honor the protected terms of each purchased plan ID.
    installed, active = _index(seed), _index(live)
    mutable = _mutable(seed)
    return all(
        _protected_terms(installed.get(key, {}), mutable) == _protected_terms(active.get(key, {}), mutable)
        for key in installed.keys() | active.keys()
    )


async def active_catalog_row(app_id: str) -> Data | None:
    """Host-only projection for billing adapters. Never expose references to clients."""
    if not isinstance(app_id, str) or not app_id:
        raise ValueError("Customer plans require an app ID.")
    row: Data | None = await _collection().find_one(
        {"_id": app_id}, {"_id": 0, "scope": 1, "live": 1, "revision": 1, "references": 1},
    )
    return row


async def live_catalog_snapshot(
    app_id: str, seed: SubscriptionsConfig, *, source: CatalogSource | None = None,
) -> tuple[SubscriptionsConfig, int]:
    """Fetch the active revision, never draft, sync secrets, or other apps' terms."""
    if not app_id:
        raise ValueError("Customer plans require the running app identity.")
    if seed.products:
        return seed, 0
    row = await source(app_id) if source else None
    if row is None:
        row = await _collection().find_one({"_id": app_id}, {"live": 1, "revision": 1})
        if not row:
            return seed, 0
    elif (row.get("app_id") != app_id or row.get("success") is not True or "live" not in row
          or type(row.get("revision")) is not int or row["revision"] < 0):
        raise RuntimeError("The subscription catalog does not match this app.")
    if row["live"] is None and row["revision"] == 0:
        return seed, 0
    live = SubscriptionsConfig.model_validate(row["live"])
    if not _compatible(seed.model_dump(mode="json"), live.model_dump(mode="json")):
        raise RuntimeError("The installed subscription contract changed. Review its feature inventory.")
    return live, row["revision"]


async def live_subscriptions(app_id: str, seed: SubscriptionsConfig) -> SubscriptionsConfig:
    return (await live_catalog_snapshot(app_id, seed))[0]


def _proposed(previous: Data, plans: list[PlanDef]) -> Data:
    proposed = deepcopy(previous)
    proposed["plans"] = [plan.model_dump(mode="json") for plan in plans]
    before, after = _index(previous), _index(proposed)
    default = previous["default_plan_id"]
    if default not in after or after[default]["price"] != before[default]["price"]:
        raise ValueError("Keep the default plan and its price.")
    if _features(previous) != _features(proposed):
        raise ValueError("Assign every live feature to at least one plan. New features require implementation.")
    mutable = _mutable(previous)
    for key, plan in after.items():
        old = before.get(key, {})
        if len(key) > 64 or len(plan["label"]) > 100 or len(plan["description"] or "") > 500:
            raise ValueError("Use a shorter plan ID, name or description.")
        if _protected_terms(plan, mutable) != _protected_terms(old, mutable):
            raise ValueError("Protected capabilities, allowances and usage limits require contract review.")
        if any(limit.get("capability_id") and limit["capability_id"] not in plan["capabilities"]
               for limit in plan["usage_limits"]):
            raise ValueError("Keep the features referenced by this plan's usage limits.")
        price = plan["price"]
        if old and bool(old["price"]) != bool(price):
            raise ValueError("Add a replacement plan to change between free and paid access.")
        if not old and not price:
            raise ValueError("Set a recurring price for the new plan.")
        if price and price != old.get("price"):
            if old and price["currency"] != old["price"]["currency"]:
                raise ValueError("Add a replacement plan to change currency.")
            if price["display"] or price["amount_cents"] > 99_999_999:
                raise ValueError("Use an exact recurring amount without a custom display override.")
    if any(any(_protected_terms(before[key], mutable)) for key in before.keys() - after.keys()):
        raise ValueError("Retiring protected grants, allowances or usage limits requires contract review.")
    pricing = proposed.get("pricing_catalog")
    if pricing:
        # Tab copy never blocks a plan change: retired plans leave every compare
        # table, and new plans stay out of it until the copy is edited.
        for group in pricing["groups"]:
            compare = group.get("compare")
            if not compare:
                continue
            if compare.get("columns") is not None:
                compare["columns"] = [key for key in compare["columns"] if key in after] or None
            for row in compare["rows"]:
                row["values"] = {key: value for key, value in row["values"].items() if key in after}
        additions = sorted(after.keys() - before.keys())
        # The default tab may show no plans (an add-on tab, or show_plans:
        # false). Empty plan lists on other tabs mean all plans, so leave
        # those unfiltered (PricingCatalogGroupDef states the one rule).
        plan_groups = [
            group["group_id"] for group in pricing["groups"]
            if group["kind"] != "add_on" and group.get("show_plans", True)
        ]
        target_id = pricing["default_group_id"]
        if additions and target_id not in plan_groups:
            if not plan_groups:
                raise ValueError("A pricing group for subscription plans is required.")
            target_id = plan_groups[0]
        for group in pricing["groups"]:
            if not group["plan_ids"]:
                continue
            group["plan_ids"] = [key for key in group["plan_ids"] if key in after]
            if group["group_id"] == target_id:
                group["plan_ids"].extend(additions)
            if not group["plan_ids"]:
                raise ValueError("Keep a plan in every pricing group.")
    return SubscriptionsConfig.model_validate(proposed).model_dump(mode="json")


def _diff(previous: Data, proposed: Data, replacements: Data) -> list[Data]:
    before, after = _index(previous), _index(proposed)
    return [{"plan_id": key, "before": before.get(key), "after": after.get(key),
             "replacement": replacements.get(key)}
            for key in sorted(before.keys() | after.keys()) if before.get(key) != after.get(key)]


class CustomerPlans:
    """One compare-and-swap document per target app, shared by chat and editor."""

    def __init__(
        self, *, app_id: str, owner_user_id: str, workspace_id: str | None, build_id: str,
        seed: SubscriptionsConfig, seller_id: str | None = None, adapter: CatalogPublisher | None = None,
        collection: Any = None,
    ):
        if not all((app_id, owner_user_id, build_id)) or seed.products:
            raise ValueError("An accepted single-product subscription build is required.")
        self.app_id, self.owner_user_id, self.build_id = app_id, owner_user_id, build_id
        self.scope = dict(app_id=app_id, owner_user_id=owner_user_id, workspace_id=workspace_id,
                          seller_id=seller_id, build_id=build_id)
        self.seed = seed.model_dump(mode="json")
        self.adapter = adapter
        self.collection = _collection() if collection is None else collection

    async def _get(self) -> Data:
        row: Data | None = await self.collection.find_one({"_id": self.app_id})
        if row is None:
            row = dict(_id=self.app_id, scope=self.scope, version=0, revision=0, live=self.seed,
                       draft=None, replacements={}, preview=None, history=[], chat_id=None,
                       sync={"status": "ready"}, references={})
            try:
                await self.collection.insert_one(deepcopy(row))
            except DuplicateKeyError:
                row = await self.collection.find_one({"_id": self.app_id})
        if not row or any(row["scope"][key] != value for key, value in self.scope.items() if key != "build_id"):
            raise PermissionError("The selected app's billing authority changed.")
        if not _compatible(self.seed, row["live"]):
            raise RuntimeError("The implemented feature inventory changed. Review the contract before editing.")
        if row["scope"]["build_id"] != self.build_id:
            if self.build_id in row.get("superseded_builds", []):
                raise RuntimeError("The selected build is no longer current.")
            if row["sync"]["status"] not in {"ready", "synced", "failed"}:
                raise RuntimeError("The selected build changed while an edit was open. Review the pending edit.")
            # A host must obtain its build from the current accepted registry,
            # never from a client. Compatible regeneration retains live terms.
            row.setdefault("superseded_builds", []).append(row["scope"]["build_id"])
            row.update(scope=self.scope, preview=None, chat_id=None)
            await self._write(row)
        return row

    async def _write(self, row: Data) -> None:
        version = row["version"]
        row["version"] = version + 1
        result = await self.collection.replace_one({"_id": self.app_id, "version": version}, row)
        if result.matched_count != 1:
            raise RuntimeError("Customer plans changed. Reload before continuing.")

    def _view(self, row: Data) -> Data:
        return deepcopy({
            "app_id": self.app_id, "build_id": self.build_id,
            "version": row["version"], "revision": row["revision"],
            "live": row["live"]["plans"], "draft": row["draft"]["plans"] if row["draft"] else None,
            "default_plan_id": row["live"]["default_plan_id"],
            "features": sorted(_mutable(self.seed)), "replacements": row["replacements"],
            "preview": row["preview"], "chat_id": row["chat_id"],
            "sync": {k: v for k, v in row["sync"].items() if k in {"status", "message"}},
            "can_transition": self.adapter is not None,
            "history": [{k: item[k] for k in ("revision", "actor_id", "published_at")} for item in row["history"]],
        })

    async def read(self) -> Data:
        return self._view(await self._get())

    async def bind_chat(self, chat_id: str, expected_version: int) -> None:
        """Bind a server-created designer session without granting publish authority."""
        row = await self._get()
        self._check_version(row, expected_version)
        if not chat_id or row["sync"]["status"] not in {"ready", "synced"}:
            raise RuntimeError("Resolve the pending publication before editing.")
        row["chat_id"] = chat_id
        await self._write(row)

    @classmethod
    async def stage_chat(
        cls, *, app_id: str, owner_user_id: str, build_id: str, chat_id: str, version: int,
        seed: SubscriptionsConfig, proposal: SubscriptionsConfig,
    ) -> Data:
        """A chat may stage bounded plan edits only, never publish or sync."""
        collection = _collection()
        row = await collection.find_one({"_id": app_id, "chat_id": chat_id, "version": version})
        if not row or not chat_id or row["scope"]["owner_user_id"] != owner_user_id or row["scope"]["build_id"] != build_id:
            raise RuntimeError("The draft or session changed. Reopen Customer plans to review it.")
        catalog = cls(**row["scope"], collection=collection, seed=seed)
        proposed = _proposed(row["live"], proposal.plans)
        if proposed != proposal.model_dump(mode="json"):
            raise ValueError("Changing contract settings requires a separate app refinement.")
        return await catalog.apply(owner_user_id, {
            "action": "save", "version": version, "plans": proposed["plans"],
            "replacements": {k: v for k, v in row["replacements"].items()
                             if k not in _index(proposed) and v in _index(proposed)},
        })

    async def _preview(self, row: Data, transition: bool) -> Data:
        changes = _diff(row["live"], row["draft"], row["replacements"])
        if not changes:
            raise ValueError("Make a change before previewing this draft.")
        if transition and self.adapter is None:
            raise ValueError("A billing adapter is required to change existing subscriptions.")
        if transition and any(not item["after"] and not item["replacement"] for item in changes):
            raise ValueError("Choose a replacement for each retired plan before moving subscribers.")
        if self.adapter:
            impact = await self.adapter.preview(**self._arguments(row))
        else:
            impact = {"affected": 0, "recipients": []}
            store = SubscriptionsConfig.model_validate(row["live"]).assignment_store
            if store:
                grants = get_mongo_client()[_default_database_name()][collection_name_for_alias(store.data_alias)]
                query = {store.app_id_field: self.app_id, store.status_field: {"$in": store.active_statuses},
                         store.plan_id_field: {"$in": [item["plan_id"] for item in changes if item["before"]]}}
                impact["affected"] = await grants.count_documents(query)
                # Existing unpinned grants must never silently follow a new plan.
                if impact["affected"]:
                    if not store.plan_snapshot_field:
                        raise ValueError("Pin existing subscriber terms before publishing.")
                    query[f"{store.plan_snapshot_field}.granted_capabilities"] = {"$not": {"$type": "array"}}
                    if await grants.find_one(query, {"_id": 1}):
                        raise ValueError("Pin existing subscriber terms before publishing.")
        if type(impact.get("affected")) is not int or impact["affected"] < 0:
            raise ValueError("The subscriber impact could not be verified.")
        preview = {**impact, "changes": changes, "transition": transition}
        preview["preview_id"] = _digest([self.scope, row["revision"], preview])
        return preview

    def _arguments(self, row: Data) -> Data:
        return deepcopy(dict(scope={**self.scope, "references": row.get("pending_references", row["references"])},
                             previous=row["live"], proposed=row["draft"], replacements=row["replacements"]))

    async def _publish(self, row: Data, change: _Change) -> None:
        preview = row["preview"]
        if not preview or preview["preview_id"] != change.preview_id:
            raise RuntimeError("Review the current subscriber impact before publishing.")
        if preview["transition"] != change.confirm_transition:
            raise ValueError("Separately confirm moving existing subscribers at renewal.")
        retry = row["sync"]["status"] in {"pending", "syncing", "failed"}
        if not retry and await self._preview(row, preview["transition"]) != preview:
            raise RuntimeError("Subscriber impact changed. Preview again before publishing.")
        if self.scope["seller_id"] and not self.adapter:
            raise PermissionError("The configured seller requires an authorized billing adapter.")
        revision = row["revision"] + 1
        if self.adapter:
            row["sync"] = {"status": "syncing", "until": time.time() + 120}
            await self._write(row)
            try:
                result = await self.adapter.sync(
                    **self._arguments(row), revision=revision, transition=preview["transition"],
                    preview=deepcopy(preview), idempotency_key=preview["preview_id"],
                )
                status = result["status"]
                if status not in {"pending", "synced", "failed"}:
                    raise ValueError("Invalid sync result")
                if "references" in result:
                    row["pending_references"] = result["references"]
                row["sync"] = {"status": status, "message": result.get("message")}
            except Exception:
                row["sync"] = {"status": "failed", "message": "Sync was interrupted. Retry to reconcile this revision."}
            if row["sync"]["status"] != "synced":
                return
        row["history"].append(dict(
            revision=row["revision"], catalog=row["live"], actor_id=self.owner_user_id,
            references=row["references"],
            published_at=datetime.now(UTC).isoformat(), scope=row["scope"], transition=preview["transition"],
            preview_id=preview["preview_id"],
        ))
        row.update(live=row["draft"], draft=None, preview=None, replacements={}, revision=revision,
                   references=row.pop("pending_references", row["references"]),
                   sync={"status": "synced", "message": row["sync"].get("message")}, chat_id=None)

    async def apply(self, actor_id: str, body: Data) -> Data:
        if actor_id != self.owner_user_id:
            raise PermissionError("Only this app's owner can edit customer plans.")
        change = _Change.model_validate(body)
        row = await self._get()
        self._check_version(row, change.version)
        if (row["sync"]["status"] == "failed" and row["draft"]
                and change.action in {"discard", "preview"}):
            # Failed provisioning never selected a live version. Explicitly
            # abandoning that attempt must not promote its staged references
            # or pass them into a new preview. Only a retry may reuse them.
            row.pop("pending_references", None)
            row.update(preview=None, sync={"status": "ready"})
        elif row["sync"]["status"] in {"syncing", "pending", "failed"} and change.action != "publish":
            raise RuntimeError("Reconcile the pending sync before making another change.")
        if change.action == "save" and change.plans:
            retired = set().union(*(_index(item["catalog"]).keys() for item in row["history"])) - _index(row["live"]).keys()
            if any(plan.plan_id in retired for plan in change.plans):
                raise ValueError("Retired plan IDs cannot be reused. Choose a new ID or restore a revision.")
            proposed = _proposed(row["live"], change.plans)
            before, after = _index(row["live"]), _index(proposed)
            if any(key not in before or key in after or value not in after
                   for key, value in change.replacements.items()):
                raise ValueError("Choose an active replacement for each retired plan.")
            row.update(draft=proposed, preview=None, replacements=change.replacements, chat_id=None)
        elif change.action == "discard":
            row.update(draft=None, preview=None, replacements={}, chat_id=None)
        elif change.action == "rollback":
            item = next((item for item in row["history"] if item["revision"] == change.revision), None)
            if not item or row["draft"]:
                raise ValueError("Discard pending edits and choose a saved revision.")
            row.update(draft=item["catalog"], preview=None, replacements={}, chat_id=None)
        elif change.action == "preview" and row["draft"]:
            row["preview"] = await self._preview(row, change.transition)
            row["chat_id"] = None
        elif change.action == "publish" and row["draft"]:
            await self._publish(row, change)
        else:
            raise ValueError("A saved draft is required.")
        await self._write(row)
        return self._view(row)

    @staticmethod
    def _check_version(row: Data, expected: int) -> None:
        if row["version"] != expected or row["sync"].get("until", 0) > time.time():
            raise RuntimeError("Customer plans changed or are syncing. Reload before continuing.")
