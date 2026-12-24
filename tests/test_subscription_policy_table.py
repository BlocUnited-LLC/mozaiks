"""The subscription policy table (ADR 0029) parses and its rows are complete.

The table states the rules in plain language. No runtime code reads it yet, so
this test pins its shape: a strict parse, unique row ids, consistent access
rows, the signed limits, the tier ladder and the rows later work packages rely
on. The planned strict loader (``policy_spec.py``) takes this over.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
TABLE_PATH = REPO_ROOT / "mozaiksai" / "core" / "subscriptions" / "policy_table.yaml"

ROW_SECTIONS = (
    "access",
    "resolution",
    "writes",
    "grants",
    "plan_changes",
    "offers",
    "catalog_rules",
    "lifecycle",
    "orders",
    "owner_share",
    "payouts",
)


class _UniqueKeyLoader(yaml.SafeLoader):
    """A safe loader that refuses a mapping with a repeated key."""


def _construct_unique_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _value_node in node.value:
        key = loader.construct_object(key_node)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate key {key!r}", key_node.start_mark
            )
        seen.add(key)
    return loader.construct_mapping(node)


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


def _load(text: str) -> Any:
    # _UniqueKeyLoader is a SafeLoader subclass, so this is a safe load.
    return yaml.load(text, Loader=_UniqueKeyLoader)


@pytest.fixture(scope="module")
def table() -> dict[str, Any]:
    loaded = _load(TABLE_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for section in ROW_SECTIONS:
        entries = table[section]
        assert isinstance(entries, list) and entries, f"{section} must be a non-empty list"
        rows.extend(entries)
    return rows


def _row(table: dict[str, Any], section: str, row_id: str) -> dict[str, Any]:
    matches = [row for row in table[section] if row["id"] == row_id]
    assert len(matches) == 1, f"{section} must contain exactly one row {row_id!r}"
    return matches[0]


def test_duplicate_keys_are_refused() -> None:
    with pytest.raises(yaml.constructor.ConstructorError, match="duplicate key"):
        _load("limits:\n  max_past_due_days: 30\n  max_past_due_days: 60\n")


def test_schema_version(table: dict[str, Any]) -> None:
    assert table["schema_version"] == "mozaiks.subscription_policy_table.v1"


def test_row_ids_are_unique_and_every_row_has_a_rule(table: dict[str, Any]) -> None:
    flow_names = set(table["flow_names"])
    assert flow_names == {"subscriptions", "token_purchases", "one_time_sales", "marketplace_payouts"}
    ids: list[str] = []
    for row in _rows(table):
        assert isinstance(row.get("id"), str) and row["id"], row
        ids.append(row["id"])
        assert isinstance(row.get("rule"), str) and row["rule"].strip(), row["id"]
        # Binding tests run a row only when the runtime supports its flows, so
        # every row must say which flows it applies to (ADR 0029, Trust split).
        flows = row.get("flows")
        assert isinstance(flows, list) and flows, f"{row['id']} must list its flows"
        assert len(flows) == len(set(flows)), row["id"]
        assert set(flows) <= flow_names, row["id"]
    duplicates = sorted({row_id for row_id in ids if ids.count(row_id) > 1})
    assert not duplicates, f"duplicate row ids: {duplicates}"


# The time windows, as predicates over two facts about "now": whether the
# renewal backstop (period_end plus renewal_backstop_hours) has passed, and
# whether max_past_due_days have passed since status_since. This restates the
# prose of the table's `windows` section; a new window must be added here.
_WINDOW_PREDICATES = {
    "any": lambda backstop_passed, past_due_days_passed: True,
    "before_backstop_end": lambda backstop_passed, past_due_days_passed: not backstop_passed,
    "after_backstop_end": lambda backstop_passed, past_due_days_passed: backstop_passed,
    "within_past_due_limit": lambda backstop_passed, past_due_days_passed: (
        not backstop_passed and not past_due_days_passed
    ),
    "beyond_past_due_limit": lambda backstop_passed, past_due_days_passed: (
        backstop_passed or past_due_days_passed
    ),
}


def _access_inputs(table: dict[str, Any]) -> list[tuple[str | None, str | None, bool, bool]]:
    """Every (status, plan, backstop_passed, past_due_days_passed) input.

    ``None`` status and plan mean there is no subscription record.
    """
    times = [(backstop, days) for backstop in (False, True) for days in (False, True)]
    inputs: list[tuple[str | None, str | None, bool, bool]] = [
        (None, None, backstop, days) for backstop, days in times
    ]
    # 'pending' stands for any stored status outside statuses.canonical (earlier
    # code wrote it for past-due, incomplete and paused subscriptions).
    for status in [*table["statuses"]["canonical"], _NON_CANONICAL_STATUS]:
        for plan in ("in_catalog", "not_in_catalog"):
            inputs.extend((status, plan, backstop, days) for backstop, days in times)
    return inputs


_NON_CANONICAL_STATUS = "pending"


def _row_matches(
    row: dict[str, Any],
    status: str | None,
    plan: str | None,
    backstop: bool,
    days: bool,
    canonical: frozenset[str] = frozenset(),
) -> bool:
    if row["status"] == "none":
        status_ok = status is None
    elif row["status"] == "any":
        status_ok = status is not None
    elif row["status"] == "not_canonical":
        status_ok = status is not None and status not in canonical
    else:
        status_ok = row["status"] == status
    plan_ok = row["plan"] == "any" or row["plan"] == plan
    return status_ok and plan_ok and _WINDOW_PREDICATES[row["window"]](backstop, days)


def _first_match(
    table: dict[str, Any], status: str | None, plan: str | None, backstop: bool, days: bool
) -> dict[str, Any] | None:
    canonical = frozenset(table["statuses"]["canonical"])
    for row in table["access"]:
        if _row_matches(row, status, plan, backstop, days, canonical):
            return row
    return None


def test_access_rows_are_consistent(table: dict[str, Any]) -> None:
    statuses = table["statuses"]
    canonical = set(statuses["canonical"])
    access_statuses = set(statuses["access"])
    assert len(statuses["canonical"]) == len(canonical)
    assert access_statuses <= canonical
    assert table["access_evaluation"] == "first_match"
    assert set(table["windows"]) == set(_WINDOW_PREDICATES)
    assert set(table["plan_conditions"]) == {"any", "in_catalog", "not_in_catalog"}

    for row in table["access"]:
        assert row["status"] in canonical | {"none", "any", "not_canonical"}, row["id"]
        assert _NON_CANONICAL_STATUS not in canonical
        assert row["plan"] in table["plan_conditions"], row["id"]
        assert row["window"] in table["windows"], row["id"]
        assert row["access"] in {"record_plan", "default_plan"}, row["id"]
        if row["access"] == "record_plan":
            assert row["status"] in access_statuses, row["id"]
            assert row["plan"] == "in_catalog", row["id"]


def test_access_rows_are_total_and_every_row_is_reachable(table: dict[str, Any]) -> None:
    # access_evaluation is first_match on the typed fields alone, as the
    # resolver, the oracle and the kill matrix will read it. Every input must
    # find a row, and every row must decide at least one input; a row that a
    # row above it always shadows is a rule that can never apply.
    reached: set[str] = set()
    for status, plan, backstop, days in _access_inputs(table):
        row = _first_match(table, status, plan, backstop, days)
        assert row is not None, (status, plan, backstop, days)
        reached.add(row["id"])
        if plan == "not_in_catalog" or status not in table["statuses"]["access"]:
            assert row["access"] == "default_plan", (row["id"], status, plan)
    unreachable = [row["id"] for row in table["access"] if row["id"] not in reached]
    assert not unreachable, f"access rows no input reaches: {unreachable}"


@pytest.mark.parametrize(
    ("status", "plan", "backstop_passed", "past_due_days_passed", "row_id"),
    [
        (None, None, False, False, "access.no_record"),
        ("active", "in_catalog", False, False, "access.active"),
        ("active", "not_in_catalog", False, False, "access.unknown_plan"),
        ("active", "in_catalog", True, False, "access.active_after_backstop"),
        ("trialing", "in_catalog", False, True, "access.trialing"),
        ("past_due", "in_catalog", False, False, "access.past_due_within_limit"),
        ("past_due", "in_catalog", False, True, "access.past_due_beyond_limit"),
        ("past_due", "in_catalog", True, False, "access.past_due_beyond_limit"),
        ("cancelled", "in_catalog", False, False, "access.cancelled"),
        ("pending", "in_catalog", False, False, "access.unknown_status"),
        ("pending", "not_in_catalog", False, False, "access.unknown_plan"),
    ],
)
def test_access_first_match_examples(
    table: dict[str, Any],
    status: str | None,
    plan: str | None,
    backstop_passed: bool,
    past_due_days_passed: bool,
    row_id: str,
) -> None:
    row = _first_match(table, status, plan, backstop_passed, past_due_days_passed)
    assert row is not None and row["id"] == row_id


def test_signed_limits(table: dict[str, Any]) -> None:
    assert table["limits"] == {
        "max_past_due_days": 30,
        "renewal_backstop_hours": 72,
        "deletion_restore_days": 14,
    }


def test_tier_ladder(table: dict[str, Any]) -> None:
    tiers = table["tiers"]
    ladder = tiers["ladder"]
    assert [tier["rank"] for tier in ladder] == list(range(len(ladder))) == [0, 1, 2, 3, 4]
    assert [tier["tier"] for tier in ladder] == ["free", "basic", "plus", "pro", "premium"]
    unpriced = [tier["tier"] for tier in ladder if not tier["priced"]]
    assert unpriced == [tiers["default_plan_id"]] == ["free"]
    priced = [tier for tier in ladder if tier["priced"]]
    assert tiers["max_paid_tiers"] == len(priced) == 4
    assert tiers["max_paid_tiers_proposed"] == 3


def test_currency_bounds(table: dict[str, Any]) -> None:
    money = table["money"]
    codes = [currency["code"] for currency in money["currencies"]]
    assert len(codes) == len(set(codes)) and codes
    for currency in money["currencies"]:
        assert currency["minor_unit_digits"] == 2, currency["code"]
        assert 0 < currency["min_amount_cents"] < currency["max_amount_cents"], currency["code"]
    assert table["intervals"]["values"] == ["month", "year"]


def test_net_of_credit_grant(table: dict[str, Any]) -> None:
    row = _row(table, "grants", "grants.paid_period")
    assert row["formula"].strip()
    assert set(row["terms"]) == {"A_P", "L_P", "V", "c_Q", "A_Q", "L_Q"}
    for term in row["terms"]:
        assert term in row["formula"], term


@pytest.mark.parametrize(
    ("row_id", "when", "takes_effect", "credit"),
    [
        ("plan_change.upgrade", "target_rank_higher", "now_new_period", True),
        ("plan_change.downgrade", "target_rank_lower", "end_of_period", False),
        ("plan_change.same_rank", "target_rank_equal", "now_new_period", True),
    ],
)
def test_plan_changes(
    table: dict[str, Any], row_id: str, when: str, takes_effect: str, credit: bool
) -> None:
    row = _row(table, "plan_changes", row_id)
    assert row["when"] == when
    assert row["takes_effect"] == takes_effect
    assert row["credit_for_unused_time"] is credit


def test_lifecycle_rows(table: dict[str, Any]) -> None:
    deletion = _row(table, "lifecycle", "lifecycle.subject_deletion")
    # The notice the customer confirms names every consequence of deleting.
    for fact in ("ends their access immediately", "stops every future", "does not automatically refund",
                 "within 14 days", "DELETION_NOTICE_NOT_CONFIRMED"):
        assert fact in deletion["rule"], fact
    restore = _row(table, "lifecycle", "lifecycle.subject_deletion_restore")
    assert "within 14" in restore["rule"]
    # Restoring never re-enables renewal or reverses a refund on its own.
    assert "does not turn renewal back on" in restore["rule"]
    assert "until the customer chooses to renew it" in restore["rule"]
    assert "a refunded order stays refunded" in restore["rule"]
    erasure = _row(table, "lifecycle", "lifecycle.subject_deletion_erasure")
    assert "SUBJECT_DELETED" in erasure["rule"] and "After 14 days" in erasure["rule"]
    stops = _row(table, "lifecycle", "lifecycle.app_stops_selling")
    assert "APP_NOT_SELLING" in stops["rule"]
    assert set(stops["triggers"]) == {
        "owner_stops_selling",
        "app_deleted",
        "app_suspended",
        "hosting_ended",
        "credential_revoked",
        "required_plan_lapsed",
    }
    # A safety suspension is not "stopping sales": access ends at once and
    # customers are refunded, at the owner's cost.
    safety = _row(table, "lifecycle", "lifecycle.app_suspended_for_safety")
    assert safety["triggers"] == ["app_suspended_for_safety"]
    assert "lose" in safety["rule"] and "immediately" in safety["rule"] and "APP_SUSPENDED" in safety["rule"]
    refunds = _row(table, "lifecycle", "lifecycle.safety_suspension_refunds")
    assert "unused days" in refunds["rule"] and "not yet used" in refunds["rule"]
    # Tokens a subscription included are covered by the time refund only.
    assert "never refunded a second time" in refunds["rule"]
    # Unused pack tokens are what is left of each pack, never derived from the
    # balance (test_unused_pack_tokens_follow_each_pack checks the arithmetic).
    assert "balance)" not in refunds["formula"]
    assert "remaining_p" in refunds["formula"]
    costs = _row(table, "lifecycle", "lifecycle.safety_suspension_costs")
    # The one-business-day commitment is to open the refund, not to send money.
    assert "Within one business day of the suspension, MozaiksPay opens a refund" in costs["rule"]
    assert "does not mean the money has been sent" in costs["rule"]
    assert "nothing promises receipt by a set time" in costs["rule"]
    assert '"pending funding" and the refund goes to support' in costs["rule"]
    assert "pays customers first" not in costs["rule"]
    # Who pays after a mistaken suspension is not decided by this table.
    assert "mistake" not in costs["rule"] and "mistake" not in costs["owner_decision"]
    shortfall = _row(table, "lifecycle", "lifecycle.safety_suspension_shortfall")
    assert "nothing promises that MozaiksPay" in shortfall["rule"]
    assert "Live sales stay disabled until the owner explicitly approves" in shortfall["rule"]
    assert "SHORTFALL_POLICY_NOT_APPROVED" in shortfall["rule"]
    assert "silence" in shortfall["rule"] and "mistake" in shortfall["rule"]
    assert shortfall["owner_decision"].startswith("Not decided by this table.")
    codes = {entry["code"] for entry in table["codes"]}
    assert {"SHORTFALL_POLICY_NOT_APPROVED", "APP_SUSPENDED", "DELETION_NOTICE_NOT_CONFIRMED"} <= codes


def test_restore_window_matches_the_limit(table: dict[str, Any]) -> None:
    days = table["limits"]["deletion_restore_days"]
    for row_id in ("lifecycle.subject_deletion", "lifecycle.subject_deletion_restore",
                   "lifecycle.subject_deletion_erasure"):
        assert f"{days} days" in _row(table, "lifecycle", row_id)["rule"], row_id


def test_each_stop_trigger_has_exactly_one_row(table: dict[str, Any]) -> None:
    triggers: list[str] = []
    for row in table["lifecycle"]:
        triggers.extend(row.get("triggers", []))
    repeated = sorted({trigger for trigger in triggers if triggers.count(trigger) > 1})
    assert not repeated, f"triggers claimed by more than one lifecycle row: {repeated}"


def test_every_flow_stops_selling(table: dict[str, Any]) -> None:
    # Every flow takes a payment at checkout, so however an app stops selling
    # (at period end, or at once for safety) no flow may keep taking money.
    stop_rows = [row for row in table["lifecycle"] if row.get("triggers")]
    assert [row["id"] for row in stop_rows] == [
        "lifecycle.app_stops_selling",
        "lifecycle.app_suspended_for_safety",
    ]
    for row in stop_rows:
        assert set(row["flows"]) == set(table["flow_names"]), row["id"]


def test_owner_decision_rows(table: dict[str, Any]) -> None:
    # Defaults the owner confirms explicitly before live sales. A row that sets
    # a new default beyond the agreed design carries one, so the owner sees it
    # as a choice; so does every owner_share row stating the owner's
    # 2026-12-17 fee rule, which the hosted service has not shipped yet. A row
    # restating existing pack behaviour (orders.stock_reduced_once) does not
    # (ADR 0029).
    marked = {row["id"] for row in _rows(table) if "owner_decision" in row}
    assert marked == {
        "plan_change.same_rank",
        "lifecycle.subject_deletion",
        "lifecycle.subject_deletion_restore",
        "lifecycle.safety_suspension_refunds",
        "lifecycle.safety_suspension_costs",
        "lifecycle.safety_suspension_shortfall",
        "owner_share.subscriptions",
        "owner_share.token_purchases",
        "owner_share.one_time_sales",
        "owner_share.marketplace_payouts",
        "owner_share.mozaiks_own_sales",
        "owner_share.available_after_settlement",
        "owner_share.refund_or_dispute_reverses",
        "payouts.owner_payouts_off_until_approved",
        "grants.token_pack",
    }
    for row in _rows(table):
        if "owner_decision" in row:
            assert isinstance(row["owner_decision"], str) and row["owner_decision"].strip()
    assert table["money"]["owner_decision"].strip()


def test_owner_share_basis_for_every_flow(table: dict[str, Any]) -> None:
    # One MozaiksPay fee rule: fee_bps of the full sale price, rounded down.
    # The processor's fee is never deducted first. The hosted service ships it
    # in BlocUnited-LLC/mozaiks-app#722, so every fee row says it is Planned.
    for flow in table["flow_names"]:
        row = _row(table, "owner_share", f"owner_share.{flow}")
        assert row["flows"] == [flow]
        assert row["basis"] == "gross_sale_price"
        assert "floor(amount * fee_bps / 10000)" in row["formula"]
        assert "processing_fee" not in row["formula"] and "net" not in row["formula"]
        assert "Planned: BlocUnited-LLC/mozaiks-app#722" in row["owner_decision"]
    assert _row(table, "owner_share", "owner_share.marketplace_payouts")["remainder_to"] == "seller"
    mozaiks = _row(table, "owner_share", "owner_share.mozaiks_own_sales")
    assert mozaiks["remainder_to"] == "mozaiks"
    assert "owner_share = 0" in mozaiks["formula"]
    assert "Planned: BlocUnited-LLC/mozaiks-app#722" in mozaiks["owner_decision"]
    tokens = _row(table, "owner_share", "owner_share.token_purchases")
    assert "held earnings" in tokens["rule"]
    recorded = _row(table, "owner_share", "owner_share.recorded_on_each_payment")
    assert "never repriced" in recorded["rule"]


def test_backstop_is_added_to_the_period_end_once(table: dict[str, Any]) -> None:
    # A hosted store keeps period_end plus the backstop as its own expiry, so
    # the windows name the period end, never a stored expiry.
    for name, prose in table["windows"].items():
        assert "expires_at" not in prose, name
    assert "period_end plus renewal_backstop_hours" in table["windows"]["before_backstop_end"]


def test_tokens_are_taken_back_only_on_refund_or_chargeback(table: dict[str, Any]) -> None:
    # The runtime debits tokens for refund_applied and chargeback_applied
    # fulfillment commands (mozaiksai/core/billing/fulfillment.py).
    ids = {row["id"] for row in table["grants"]}
    assert "grants.never_taken_back" not in ids
    row = _row(table, "grants", "grants.taken_back_only_on_refund")
    assert "refund" in row["rule"] and "chargeback" in row["rule"]


def test_existing_subscribers_keep_pinned_terms(table: dict[str, Any]) -> None:
    # Customer plans (mozaiksai/core/runtime/app/live_catalog.py) edits the
    # offer for new sales; existing subscribers keep their pinned terms.
    ids = {row["id"] for row in table["catalog_rules"]}
    assert "catalog.sold_plans_frozen" not in ids
    row = _row(table, "catalog_rules", "catalog.subscribers_keep_pinned_terms")
    assert "pinned" in row["rule"] and "new sales" in row["rule"]


def test_owner_payouts_row_names_the_real_control(table: dict[str, Any]) -> None:
    ids = {row["id"] for row in table["payouts"]}
    assert "payouts.setup_before_live_sales" not in ids
    row = _row(table, "payouts", "payouts.owner_payouts_off_until_approved")
    assert "real_payouts" in row["rule"]
    assert "MOZAIKS_PAYOUT_COMPLIANCE_APPROVED_AT" in row["rule"]
    assert "stops no sale" in row["rule"]
    codes = {entry["code"] for entry in table["codes"]}
    assert "PAYOUT_ONBOARDING_REQUIRED_TO_SELL" not in codes


def _unused_pack_tokens(events: list[tuple[str, int]]) -> list[int]:
    """Each pack's unused tokens under lifecycle.safety_suspension_refunds.

    Events in order: ("grant", n) for plan or granted tokens, ("pack", n) for a
    pack bought, ("use", n) for tokens spent. A use is charged when it happens,
    to granted tokens first and then the oldest pack.
    """
    granted = 0
    packs: list[int] = []
    for kind, amount in events:
        if kind == "grant":
            granted += amount
        elif kind == "pack":
            packs.append(amount)
        elif kind == "use":
            take = min(granted, amount)
            granted -= take
            amount -= take
            for index, left in enumerate(packs):
                take = min(left, amount)
                packs[index] -= take
                amount -= take
        else:
            raise AssertionError(kind)
    return packs


@pytest.mark.parametrize(
    ("events", "unused"),
    [
        # The review case: spent pack tokens stay spent when free tokens arrive.
        ([("pack", 100), ("use", 100), ("grant", 100)], [0]),
        # Plan tokens are used before pack tokens.
        ([("grant", 300), ("pack", 100), ("use", 350)], [50]),
        # Older packs are used before newer ones.
        ([("pack", 100), ("pack", 100), ("use", 150)], [0, 50]),
        # A grant after a pack is used first by later uses.
        ([("pack", 100), ("grant", 50), ("use", 50)], [100]),
    ],
)
def test_unused_pack_tokens_follow_each_pack(
    table: dict[str, Any], events: list[tuple[str, int]], unused: list[int]
) -> None:
    refunds = _row(table, "lifecycle", "lifecycle.safety_suspension_refunds")
    assert "buy 100, spend 100, receive 100 free" in " ".join(refunds["rule"].split())
    assert _unused_pack_tokens(events) == unused
    # The balance cannot give the answer: in the review case it is 100, and
    # min(tokens bought in packs, balance) would wrongly refund 100.
    if events == [("pack", 100), ("use", 100), ("grant", 100)]:
        balance = sum(n for k, n in events if k != "use") - sum(n for k, n in events if k == "use")
        assert balance == 100 and sum(_unused_pack_tokens(events)) == 0


def test_customer_plans_protect_the_free_plan_identity_and_price_only() -> None:
    # catalog.subscribers_keep_pinned_terms says the Free plan's identity and
    # price are protected and its editable features can move. Exercise the
    # editor's own check, not the wording.
    from mozaiksai.core.runtime.app.live_catalog import _proposed
    from mozaiksai.core.runtime.app.subscriptions_loader import PlanDef, SubscriptionsConfig

    feature = "feature.module.reports.export_report"
    previous = SubscriptionsConfig.model_validate({
        "schema_version": "mozaiks.subscriptions.v1", "label": "Reports", "default_plan_id": "free",
        "plans": [
            {"plan_id": "free", "label": "Free", "capabilities": [feature]},
            {"plan_id": "team", "label": "Team", "price": {"amount_cents": 900}, "capabilities": [feature]},
        ],
    }).model_dump(mode="json")

    def plans(free: dict[str, Any], team: dict[str, Any]) -> list[PlanDef]:
        return [PlanDef.model_validate(free), PlanDef.model_validate(team)]

    team = {"plan_id": "team", "label": "Team", "price": {"amount_cents": 900}, "capabilities": [feature]}
    # Moving the feature off Free is accepted: the action becomes paid.
    moved = _proposed(previous, plans({"plan_id": "free", "label": "Free", "capabilities": []}, team))
    assert [plan["capabilities"] for plan in moved["plans"]] == [[], [feature]]
    # Dropping the Free plan or pricing it is refused.
    with pytest.raises(ValueError, match="Keep the default plan and its price"):
        _proposed(previous, [PlanDef.model_validate(team)])
    with pytest.raises(ValueError, match="Keep the default plan and its price"):
        _proposed(previous, plans(
            {"plan_id": "free", "label": "Free", "price": {"amount_cents": 100}, "capabilities": [feature]}, team,
        ))
    row = _row(_load(TABLE_PATH.read_text(encoding="utf-8")), "catalog_rules",
               "catalog.subscribers_keep_pinned_terms")
    assert "the Free plan's identity or price" in " ".join(row["rule"].split())
    assert "an action that was free a paid one" in " ".join(row["rule"].split())


def test_token_pack_mismatch_names_the_conflict_with_722(table: dict[str, Any]) -> None:
    row = _row(table, "grants", "grants.token_pack")
    decision = " ".join(row["owner_decision"].split())
    assert "BlocUnited-LLC/mozaiks-app#722" in decision
    assert "#722 credits 100, this row refuses the grant" in decision


def test_unproven_items_are_named(table: dict[str, Any]) -> None:
    entries = table["unproven"]
    assert [entry["id"] for entry in entries] == [
        "unproven.yearly_billing",
        "unproven.non_usd_currencies",
        "unproven.trial_tokens",
    ]
    known = set(table) | {row["id"] for row in _rows(table)}
    for entry in entries:
        assert entry["note"].strip(), entry["id"]
        assert entry["applies_to"] and set(entry["applies_to"]) <= known, entry["id"]


def test_codes(table: dict[str, Any]) -> None:
    codes = {entry["code"]: entry for entry in table["codes"]}
    assert len(codes) == len(table["codes"])
    assert codes["ENTITLEMENT_REQUIRED"]["http_status"] == 402
    assert codes["ENTITLEMENT_UNAVAILABLE"]["http_status"] == 503
    for entry in table["codes"]:
        assert entry["meaning"].strip(), entry["code"]
