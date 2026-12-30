"""Canonical split-pack action request contracts satisfy the closed profile.

Every workspace_handler_split capability-pack module ships action
``input_schema`` documents that import under the #484 closed-contract profile
(``mozaiks.closed_contract_profile.v1``): ``additionalProperties: false`` at
every object level, only profile keywords, and no open map/dictionary nodes.

Beyond schema import, this suite proves dispatch behavior with the real
runtime validator and that handlers still receive the same semantic values:
representative valid requests validate, unknown extras reject, missing
required properties reject, optional omissions pass, redesigned metadata /
raw_event shapes fold into the exact stored record shapes used before the
contracts closed, and every schema ``default`` removed by the closure still
exists as the handler/service code default.
"""

from __future__ import annotations

import ast
import importlib.util
import inspect
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml

from mozaiksai.core.runtime.composition.schema_validation import validate_json_schema
from mozaiksai.core.semantics.closed_contract_schema import import_closed_contract_schema

WORKSPACE = Path(__file__).resolve().parents[1]
BUILD_CONTEXT = WORKSPACE / "factory_app" / "build_context"

#: Every canonical workspace_handler_split module (pack directory, module id).
SPLIT_MODULES: tuple[tuple[str, str], ...] = (
    ("commerce", "commerce"),
    ("entitlement_dispatch", "entitlement_dispatch"),
    ("files", "files"),
    ("messaging", "messages"),
    ("mozaikspay", "billing_portal"),
    ("notifications", "notification_settings"),
    ("social", "activity_feed"),
    ("social", "friends"),
    ("social", "user_posts"),
    ("support", "support"),
)

EXPECTED_ACTION_COUNT = 72


def _module_yaml(pack: str, module: str) -> dict[str, Any]:
    path = BUILD_CONTEXT / pack / "templates" / "modules" / module / "module.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _all_actions() -> list[tuple[str, str, dict[str, Any]]]:
    actions: list[tuple[str, str, dict[str, Any]]] = []
    for pack, module in SPLIT_MODULES:
        for action in _module_yaml(pack, module).get("actions") or []:
            actions.append((pack, module, action))
    return actions


ACTIONS = _all_actions()
ACTION_IDS = [f"{pack}/{module}:{action['id']}" for pack, module, action in ACTIONS]


def _split_backends_present() -> None:
    for pack, module in SPLIT_MODULES:
        base = BUILD_CONTEXT / pack / "templates" / "modules" / module / "backend"
        assert (base / "base_handler.py").is_file(), f"{pack}/{module} lost its handler split"


def test_census_is_complete() -> None:
    """The split-pack corpus includes the support profile hydration action."""
    _split_backends_present()
    assert len(SPLIT_MODULES) == 10
    assert len(ACTIONS) == EXPECTED_ACTION_COUNT


# ---------------------------------------------------------------------------
# Closed-profile import and explicit closure at every object level
# ---------------------------------------------------------------------------


def _object_nodes(schema: Any, path: str = "$"):
    if not isinstance(schema, dict):
        return
    if schema.get("type") == "object":
        yield path, schema
        for name, child in (schema.get("properties") or {}).items():
            yield from _object_nodes(child, f"{path}.{name}")
    elif schema.get("type") == "array":
        yield from _object_nodes(schema.get("items"), f"{path}[]")


@pytest.mark.parametrize("pack,module,action", ACTIONS, ids=ACTION_IDS)
def test_action_request_imports_closed_contract(pack: str, module: str, action: dict) -> None:
    import_closed_contract_schema(action.get("input_schema") or {})


@pytest.mark.parametrize("pack,module,action", ACTIONS, ids=ACTION_IDS)
def test_every_object_level_is_explicitly_closed(pack: str, module: str, action: dict) -> None:
    schema = action.get("input_schema") or {}
    nodes = list(_object_nodes(schema))
    assert nodes, f"{action['id']} input_schema must be an object contract"
    for node_path, node in nodes:
        assert node.get("additionalProperties") is False, (
            f"{pack}/{module}:{action['id']} object node {node_path} is not explicitly closed"
        )


# ---------------------------------------------------------------------------
# Dispatch behavior with the real runtime validator
# ---------------------------------------------------------------------------


def _representative_value(schema: dict[str, Any]) -> Any:
    kind = schema.get("type")
    enum = schema.get("enum")
    if enum:
        return enum[0]
    if kind == "string":
        return "value"
    if kind == "integer":
        return 3
    if kind == "number":
        return 1.5
    if kind == "boolean":
        return True
    if kind == "null":
        return None
    if kind == "array":
        return [_representative_value(schema["items"])]
    if kind == "object":
        return _representative_request(schema, include_optional=False)
    raise AssertionError(f"unsupported representative type {kind!r}")


def _representative_request(schema: dict[str, Any], *, include_optional: bool) -> dict[str, Any]:
    request: dict[str, Any] = {}
    required = set(schema.get("required") or [])
    for name, child in (schema.get("properties") or {}).items():
        if name in required or include_optional:
            request[name] = _representative_value(child)
    return request


@pytest.mark.parametrize("pack,module,action", ACTIONS, ids=ACTION_IDS)
def test_dispatch_validation_behavior(pack: str, module: str, action: dict) -> None:
    schema = action.get("input_schema") or {}

    # A representative request carrying every property still validates.
    full = _representative_request(schema, include_optional=True)
    assert validate_json_schema(full, schema) is None

    # Omitting every optional property still validates.
    required_only = _representative_request(schema, include_optional=False)
    assert validate_json_schema(required_only, schema) is None

    # An unknown extra property now rejects.
    assert validate_json_schema({**required_only, "unknown_extra": 1}, schema) is not None

    # Dropping any one required property rejects.
    for name in schema.get("required") or []:
        broken = {key: value for key, value in required_only.items() if key != name}
        assert validate_json_schema(broken, schema) is not None, (
            f"{pack}/{module}:{action['id']} accepted a request missing required {name!r}"
        )


# ---------------------------------------------------------------------------
# Backend template loading (same seam as test_build_context_messaging_service)
# ---------------------------------------------------------------------------


def _load_backend(pack: str, module: str, names: list[str]) -> dict[str, ModuleType]:
    backend = BUILD_CONTEXT / pack / "templates" / "modules" / module / "backend"
    package = f"tests.closed_requests_{pack}_{module}_backend"
    if package not in sys.modules:
        package_module = ModuleType(package)
        package_module.__path__ = [str(backend)]
        sys.modules[package] = package_module
    loaded: dict[str, ModuleType] = {}
    for name in names:
        qualified = f"{package}.{name}"
        if qualified in sys.modules:
            loaded[name] = sys.modules[qualified]
            continue
        spec = importlib.util.spec_from_file_location(qualified, backend / f"{name}.py")
        loaded_module = importlib.util.module_from_spec(spec)
        sys.modules[qualified] = loaded_module
        spec.loader.exec_module(loaded_module)
        loaded[name] = loaded_module
    return loaded


def _ctx(**extra: Any) -> SimpleNamespace:
    async def emit(event_type: str, payload: dict) -> None:
        return None

    defaults: dict[str, Any] = {
        "user_id": "user_1",
        "app_id": "app_1",
        "workspace_id": "ws_1",
        "tenant_id": "tenant_1",
        "emit": emit,
    }
    defaults.update(extra)
    return SimpleNamespace(**defaults)


# ---------------------------------------------------------------------------
# Runtime semantic preservation for the redesigned request shapes
# ---------------------------------------------------------------------------


async def test_entitlement_metadata_entries_store_the_same_map() -> None:
    modules = _load_backend("entitlement_dispatch", "entitlement_dispatch", ["repo", "schemas", "service"])
    service = modules["service"].EntitlementDispatchService()

    captured: dict[str, Any] = {}

    class _FakeRepo:
        async def activate(self, ctx, **kwargs):
            captured.update(kwargs)

    service._repo = _FakeRepo()
    result = await service.activate_subscription(
        _ctx(),
        user_id="user_1",
        plan_id="pro",
        metadata=[
            {"key": "provider_reference", "value": "ref_9"},
            {"key": "source", "value": "checkout"},
        ],
    )
    assert result == {"activated": True, "plan_id": "pro"}
    assert captured["metadata"] == {"provider_reference": "ref_9", "source": "checkout"}


async def test_files_metadata_entries_store_the_same_map(monkeypatch) -> None:
    modules = _load_backend("files", "files", ["schemas", "policy", "repo", "service"])
    service_module = modules["service"]
    captured: dict[str, Any] = {}

    async def fake_register_file(ctx, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(service_module, "register_file", fake_register_file)
    service = service_module.FilesService()
    result = await service.upload_file(
        _ctx(),
        filename="a.txt",
        mime_type="text/plain",
        size_bytes=4,
        storage_url="prov://a",
        metadata=[{"key": "camera", "value": "front"}],
    )
    assert result["success"] is True
    assert captured["metadata"] == {"camera": "front"}
    assert captured["is_public"] is False


async def test_messaging_metadata_entries_store_the_same_map() -> None:
    modules = _load_backend("messaging", "messages", ["schemas", "policy", "repo", "service"])
    inserted: list[dict[str, Any]] = []

    class _FakeThreads:
        async def insert(self, ctx, *, record):
            inserted.append(dict(record))

    service = modules["service"].MessageService(
        threads=_FakeThreads(), messages=object(), reads=object()
    )
    result = await service.create_thread(
        _ctx(),
        title="Support",
        thread_type="support",
        related_type="support.request",
        related_id="req_1",
        metadata=[{"key": "request_id", "value": "req_1"}],
    )
    assert result["success"] is True
    assert inserted[0]["metadata"] == {"request_id": "req_1"}
    # Omitted thread defaults still apply from code.
    assert inserted[0]["scope_type"] == "app"


@pytest.fixture
def paid_checkout():
    from copy import deepcopy
    from unittest.mock import AsyncMock

    from mozaiksai.core.events.unified_event_dispatcher import (
        EventDispatchOutcome,
        EventListenerOutcome,
    )

    modules = _load_backend("commerce", "commerce", ["schemas", "policy", "repo", "service"])
    order = {
        "order_id": "ord_1", "status": "checkout_pending", "payment": {"status": "pending"},
        "items": [{"product_id": "item", "track_inventory": True, "quantity": 1}],
    }

    async def update(ctx, *, order_id, updates):
        assert order_id == order["order_id"]
        order.update(updates)
        return deepcopy(order)

    async def find_by_reference(ctx, *, provider_reference):
        return order if provider_reference and order["payment"].get("provider_reference") == provider_reference else None

    async def delivered(ctx, *, order_id, event_id):
        assert order_id == order["order_id"] and order["payment"]["pending_paid_event_id"] == event_id
        order["payment"]["pending_paid_event_id"] = None

    orders = SimpleNamespace(
        find_by_provider_reference=find_by_reference,
        get=AsyncMock(side_effect=lambda *a, **kw: deepcopy(order)),
        update=AsyncMock(side_effect=update),
        mark_paid_event_delivered=AsyncMock(side_effect=delivered),
    )
    service = modules["service"].CommerceService(
        products=SimpleNamespace(reserve_inventory=AsyncMock(return_value=True)),
        carts=object(), orders=orders, checkout_requests=SimpleNamespace(update_status=AsyncMock()),
    )
    receipt = EventDispatchOutcome("domain.commerce.order.paid", (EventListenerOutcome(0, "fixture", "ok"),))
    return service, _ctx(emit=AsyncMock(return_value=receipt)), order


@pytest.mark.parametrize(
    ("state", "reference", "replay_reference", "provider", "error"),
    [
        ("paid", "ref_1", "ref_1", "mozaikspay", None),
        ("processing", "ref_1", "ref_1", "mozaikspay", None),
        ("fulfilled", "ref_1", "ref_1", "mozaikspay", None),
        ("fulfilled", "x" * 160, "x" * 160, "mozaikspay", None),
        ("fulfilled", "ref_1", "", "mozaikspay", None),
        ("fulfilled", "", "", "mozaikspay", None),
        ("fulfilled", "ref_1", "ref_2", "mozaikspay", "payment reference conflict"),
        ("fulfilled", "", "ref_2", "mozaikspay", "payment reference conflict"),
        ("fulfilled", "ref_1", "ref_1", "other", "unsupported checkout provider"),
    ],
)
async def test_paid_checkout_replay_preserves_order_and_emits_once(
    paid_checkout, state: str, reference: str, replay_reference: str, provider: str, error: str | None,
) -> None:
    from copy import deepcopy

    service, ctx, order = paid_checkout
    first = await service.record_checkout_result(
        ctx, order_id="ord_1", status="paid", provider="mozaikspay", provider_reference=reference,
    )
    assert first["success"] and first["order"]["status"] == "paid"
    assert "pending_paid_event_id" not in first["order"]["payment"]
    if state != "paid":
        await service.update_order_status(ctx, order_id="ord_1", status=state)
    assert order["status"] == state
    before = deepcopy(order)
    writes = service.orders.update.await_count
    replay = await service.record_checkout_result(
        ctx, order_id="ord_1", status="paid", provider=provider, provider_reference=replay_reference,
    )
    if error:
        assert replay == {"success": False, "error": error, "order": None}
    else:
        assert replay["order"]["status"] == state
        assert replay["success"] and replay["idempotent"]
    assert order == before and service.orders.update.await_count == writes
    service.products.reserve_inventory.assert_awaited_once()
    service.checkout_requests.update_status.assert_awaited_once()
    service.orders.mark_paid_event_delivered.assert_awaited_once()
    assert sum(call.args[0] == "domain.commerce.order.paid" for call in ctx.emit.await_args_list) == 1


async def test_paid_checkout_refuses_an_overlong_reference_before_reservation(paid_checkout) -> None:
    service, ctx, _ = paid_checkout
    result = await service.record_checkout_result(ctx, order_id="ord_1", status="paid", provider_reference="x" * 161)
    assert result == {"success": False, "error": "payment reference too long", "order": None}
    service.products.reserve_inventory.assert_not_awaited()
    service.orders.update.assert_not_awaited()
    service.checkout_requests.update_status.assert_not_awaited()
    ctx.emit.assert_not_awaited()


@pytest.mark.parametrize("failure", ["checkout", "emit", "rejection", "receipt", "ack"])
async def test_paid_checkout_retry_finishes_interrupted_delivery(paid_checkout, failure: str) -> None:
    from mozaiksai.core.events.unified_event_dispatcher import EventDispatchOutcome
    from mozaiksai.core.runtime.composition.module_event_provenance import ModuleEventRejection

    service, ctx, order = paid_checkout
    receipt = ctx.emit.return_value
    if failure == "checkout":
        service.checkout_requests.update_status.side_effect = [RuntimeError("checkout"), None]
    elif failure == "ack":
        mark = service.orders.mark_paid_event_delivered
        original = mark.side_effect
        mark.side_effect = RuntimeError("ack")
    else:
        failed = {
            "emit": RuntimeError("emit"),
            "rejection": ModuleEventRejection("test", receipt.event_type, "undeclared", "test"),
            "receipt": EventDispatchOutcome(receipt.event_type, ()),
        }[failure]
        ctx.emit.side_effect = [failed, receipt]
    params = {"order_id": "ord_1", "status": "paid", "provider_reference": "ref_1"}
    with pytest.raises(RuntimeError):
        await service.record_checkout_result(ctx, **params)
    assert order["payment"]["status"] == "paid"
    pending = order["payment"]["pending_paid_event_id"]
    assert pending
    if failure == "ack":
        mark.side_effect = original
    order["status"] = "fulfilled"
    retried = type(service)(products=service.products, carts=service.carts,
                            orders=service.orders, checkout_requests=service.checkout_requests)
    result = await retried.record_checkout_result(ctx, **params)
    assert result["success"] and result["order"]["status"] == "fulfilled"
    assert "pending_paid_event_id" not in result["order"]["payment"]
    assert not order["payment"].get("pending_paid_event_id")
    assert (await retried.record_checkout_result(ctx, **params))["idempotent"]
    service.products.reserve_inventory.assert_awaited_once()
    service.orders.update.assert_awaited_once()
    assert service.checkout_requests.update_status.await_count == 2
    assert ctx.emit.await_count == (1 if failure == "checkout" else 2)
    for call in ctx.emit.await_args_list:
        assert call.kwargs["event_id"] == pending
        assert call.args[1]["status"] == "paid"


@pytest.mark.parametrize(("buyer", "other_failure"), [("signed-in-buyer", False), (None, False), (None, True)])
async def test_paid_callback_routes_receipt_only_to_original_signed_in_buyer(
    paid_checkout, buyer, other_failure,
) -> None:
    from unittest.mock import AsyncMock

    from mozaiksai.core.events.unified_event_dispatcher import UnifiedEventDispatcher
    from mozaiksai.core.runtime.app.module_loader import (
        LoadedModule,
        ModuleCompanionManifests,
        ModuleDefinition,
    )
    from mozaiksai.core.runtime.composition.module_event_contract import build_module_event_envelope
    from mozaiksai.core.runtime.composition.module_event_router import ModuleEventRouter

    service, ctx, order = paid_checkout
    ctx.user_id, ctx.session_id = buyer, "guest-session"
    cart = {"cart_id": "cart", "items": [{"quantity": 1, "line_total": 100}], "currency": "usd"}
    service.carts = SimpleNamespace(get_active=AsyncMock(return_value=cart), mark_converted=AsyncMock())
    service.orders.insert = AsyncMock()
    service.checkout_requests.insert = AsyncMock()
    checkout = await service.start_checkout(ctx)
    assert checkout["success"] and "buyer_is_user" not in checkout["order"]["payment"]
    order.clear()
    order.update(service.orders.insert.await_args.kwargs["doc"])
    assert order["actor_id"] == (buyer or "guest-session")

    module = BUILD_CONTEXT / "commerce" / "templates" / "modules" / "commerce"
    manifests = ModuleCompanionManifests.model_validate({
        name: yaml.safe_load((module / "contracts" / f"{name}.yaml").read_text(encoding="utf8"))
        for name in ("events", "notifications", "reactions")
    })
    loaded = LoadedModule(ModuleDefinition.model_validate(_module_yaml("commerce", "commerce")), None, module, manifests)
    dispatcher = UnifiedEventDispatcher()
    notices = []
    router = ModuleEventRouter([loaded], notification_store=notices.append)
    router.register(dispatcher)
    if other_failure:
        dispatcher.register_handler("domain.commerce.order.paid", AsyncMock(return_value=False))
    dispatched = []

    async def emit(event_type, payload, *, event_id):
        envelope = build_module_event_envelope(
            module_id="commerce", action_id="record_checkout_result", app_id=ctx.app_id,
            tenant_id=ctx.tenant_id, workspace_id=ctx.workspace_id, actor={"user_id": ctx.user_id},
            correlation_id=None, authority={"kind": "framework_internal"}, event_id=event_id,
            event_type=event_type, payload=payload,
        )
        dispatched.append(event_id)
        return await dispatcher.emit(event_type, envelope)

    ctx.user_id, ctx.emit = "payment-operator", emit
    params = {"order_id": order["order_id"], "status": "paid"}
    if other_failure:
        with pytest.raises(RuntimeError, match="dispatch needs a retry"):
            await service.record_checkout_result(ctx, **params)
        assert order["payment"]["pending_paid_event_id"] and not notices
        return
    assert (await service.record_checkout_result(ctx, **params))["success"]
    assert (await service.record_checkout_result(ctx, **params))["idempotent"]
    assert len(dispatched) == 1
    if buyer:
        notice, = notices
        assert notice["audience"]["user_ids"] == [buyer]
        assert notice["source_event_id"] == dispatched[0]
    else:
        assert not notices


async def test_commerce_raw_event_type_still_recorded() -> None:
    modules = _load_backend("commerce", "commerce", ["schemas", "policy", "repo", "service"])
    order = {"order_id": "ord_1", "status": "pending_payment", "payment": {}}
    updates_seen: dict[str, Any] = {}

    class _FakeOrders:
        async def find_by_provider_reference(self, ctx, *, provider_reference):
            return None

        async def get(self, ctx, *, order_id):
            return dict(order)

        async def update(self, ctx, *, order_id, updates):
            updates_seen.update(updates)
            return {**order, **updates}

    class _FakeCheckoutRequests:
        async def update_status(self, ctx, *, order_id, updates):
            return None

    service = modules["service"].CommerceService(
        products=object(),
        carts=object(),
        orders=_FakeOrders(),
        checkout_requests=_FakeCheckoutRequests(),
    )
    result = await service.record_checkout_result(
        _ctx(),
        order_id="ord_1",
        status="failed",
        provider="mozaikspay",
        provider_reference="ref_1",
        raw_event={"type": "checkout.session.expired"},
    )
    assert result["success"] is True
    assert updates_seen["payment_event"]["event_type"] == "checkout.session.expired"


async def test_commerce_order_summary_is_scoped_and_excludes_internal_fields() -> None:
    from unittest.mock import AsyncMock

    modules = _load_backend("commerce", "commerce", ["schemas", "policy", "repo", "service"])
    order = {
        "order_id": "private-id", "actor_id": "buyer", "status": "paid", "total_amount": 1001,
        "items": [{"title": "Notebook", "quantity": 1, "cost": 200, "product_id": "internal"}],
        "fulfillment": {"status": "not_started", "notes": "private"}, "currency": "USD",
        "payment": {"provider_reference": "internal"}, "receipt_id": "internal",
    }
    orders = SimpleNamespace(get=AsyncMock(side_effect=lambda ctx, order_id: order if order_id == "private-id" else None))
    service = modules["service"].CommerceService(
        products=object(), carts=object(), orders=orders, checkout_requests=object()
    )
    buyer = SimpleNamespace(user_id="buyer", permissions=["commerce.orders.read"])
    manager = SimpleNamespace(user_id="merchant", permissions=["commerce.orders.read", "commerce.orders.manage"])
    peer = SimpleNamespace(user_id="other", permissions=["commerce.orders.read"])
    expected = {"allowed": True, "status": "paid", "fulfillment": "not_started",
                "total_display": "USD 10.01", "items": [{"title": "Notebook", "quantity": 1}]}
    for principal in (buyer, manager):
        assert await service.get_order_summary(principal, order_id="private-id") == expected
    for principal, key in [(peer, "private-id"), (buyer, "missing"), (SimpleNamespace(), "private-id")]:
        assert await service.get_order_summary(principal, order_id=key) == {"allowed": False}


async def test_commerce_checkout_result_from_another_provider_is_refused() -> None:
    modules = _load_backend("commerce", "commerce", ["schemas", "policy", "repo", "service"])
    updates_seen: list[dict[str, Any]] = []

    class _FakeOrders:
        async def find_by_provider_reference(self, ctx, *, provider_reference):
            return None

        async def get(self, ctx, *, order_id):
            return {"order_id": order_id, "status": "checkout_pending", "payment": {"provider": "mozaikspay"}}

        async def update(self, ctx, *, order_id, updates):
            updates_seen.append(dict(updates))
            return updates

    service = modules["service"].CommerceService(
        products=object(), carts=object(), orders=_FakeOrders(), checkout_requests=object()
    )
    result = await service.record_checkout_result(
        _ctx(), order_id="ord_1", status="paid", provider="other_processor", provider_reference="ref_1"
    )
    assert result == {"success": False, "error": "unsupported checkout provider", "order": None}
    assert updates_seen == []


def test_commerce_checkout_takes_no_buyer_chosen_provider() -> None:
    modules = _load_backend("commerce", "commerce", ["schemas", "policy", "repo", "service"])
    service_module = modules["service"]
    assert service_module.CHECKOUT_PROVIDER == "mozaikspay"
    parameters = inspect.signature(service_module.CommerceService.start_checkout).parameters
    assert "payment_provider" not in parameters


async def test_user_posts_body_length_bound_is_preserved() -> None:
    modules = _load_backend("social", "user_posts", ["schemas", "policy", "repo", "service"])
    service = modules["service"].UserPostsService()

    created: list[dict[str, Any]] = []

    class _FakePosts:
        async def create(self, ctx, doc):
            created.append(dict(doc))

    service._posts = _FakePosts()

    rejected = await service.create_post(_ctx(), body="x" * 5001)
    assert rejected["success"] is False
    assert "5000" in rejected["error"]
    assert created == []

    accepted = await service.create_post(_ctx(), body="x" * 5000)
    assert accepted["success"] is True
    assert len(created) == 1

    over_comment = await service.add_comment(_ctx(), post_id="pst_1", body="y" * 2001)
    assert over_comment["success"] is False
    assert "2000" in over_comment["error"]


# ---------------------------------------------------------------------------
# Every schema default removed by the closure still exists in code
# ---------------------------------------------------------------------------


def _signature_defaults(pack: str, module: str, file_name: str, function: str) -> dict[str, Any]:
    path = BUILD_CONTEXT / pack / "templates" / "modules" / module / "backend" / file_name
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef) and node.name == function:
            args = node.args
            defaults: dict[str, Any] = {}
            kwonly = args.kwonlyargs
            for arg, default in zip(kwonly, args.kw_defaults, strict=True):
                if default is not None:
                    defaults[arg.arg] = ast.literal_eval(default)
            positional = args.args
            for arg, default in zip(
                positional[len(positional) - len(args.defaults) :], args.defaults, strict=True
            ):
                defaults[arg.arg] = ast.literal_eval(default)
            return defaults
    raise AssertionError(f"{pack}/{module} {file_name} lacks {function}")


@pytest.mark.parametrize(
    "pack,module,file_name,function,expected",
    [
        ("files", "files", "service.py", "upload_file", {"is_public": False}),
        ("messaging", "messages", "service.py", "create_thread", {"thread_type": "group", "scope_type": "app"}),
        ("messaging", "messages", "service.py", "send_message", {"message_type": "text"}),
        ("mozaikspay", "billing_portal", "service.py", "get_usage_status", {"limit": 500}),
        ("mozaikspay", "billing_portal", "service.py", "get_token_status", {"limit": 500}),
        ("mozaikspay", "billing_portal", "service.py", "start_subscription_checkout", {"customer_email": None}),
        ("support", "support", "base_handler.py", "create_support_request", {"severity": "low"}),
        (
            "support",
            "support",
            "base_handler.py",
            "list_support_requests",
            {"status": "open", "scope": "user", "limit": 50},
        ),
        ("entitlement_dispatch", "entitlement_dispatch", "service.py", "activate_subscription", {"activated_at": None, "metadata": None}),
        ("entitlement_dispatch", "entitlement_dispatch", "service.py", "deactivate_subscription", {"plan_id": None}),
    ],
)
def test_removed_schema_defaults_survive_in_code(
    pack: str, module: str, file_name: str, function: str, expected: dict[str, Any]
) -> None:
    defaults = _signature_defaults(pack, module, file_name, function)
    for name, value in expected.items():
        assert defaults.get(name) == value, (
            f"{pack}/{module} {function} lost the code default for {name!r}"
        )
