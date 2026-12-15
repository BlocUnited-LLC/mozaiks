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
        if "flows" in row:
            assert row["flows"], row["id"]
            assert set(row["flows"]) <= flow_names, row["id"]
    duplicates = sorted({row_id for row_id in ids if ids.count(row_id) > 1})
    assert not duplicates, f"duplicate row ids: {duplicates}"


def test_access_rows_are_consistent(table: dict[str, Any]) -> None:
    statuses = table["statuses"]
    canonical = set(statuses["canonical"])
    access_statuses = set(statuses["access"])
    assert len(statuses["canonical"]) == len(canonical)
    assert access_statuses <= canonical
    assert table["access_evaluation"] == "first_match"

    windows = set(table["windows"])
    covered: set[str] = set()
    for row in table["access"]:
        assert row["window"] in windows, row["id"]
        assert row["access"] in {"record_plan", "default_plan"}, row["id"]
        covered.add(row["status"])
        if row["access"] == "record_plan":
            assert row["status"] in access_statuses, row["id"]
    assert canonical | {"none"} <= covered


def test_signed_limits(table: dict[str, Any]) -> None:
    assert table["limits"] == {"max_past_due_days": 30, "renewal_backstop_hours": 72}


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
    assert "SUBJECT_DELETED" in deletion["rule"]
    stops = _row(table, "lifecycle", "lifecycle.app_stops_selling")
    assert "APP_NOT_SELLING" in stops["rule"]
    assert set(stops["triggers"]) == {
        "owner_stops_selling",
        "app_deleted",
        "hosting_ended",
        "credential_revoked",
        "required_plan_lapsed",
    }


def test_owner_share_basis_for_every_flow(table: dict[str, Any]) -> None:
    for flow in table["flow_names"]:
        row = _row(table, "owner_share", f"owner_share.{flow}")
        assert row["flows"] == [flow]
        assert row["basis"] == "net_of_processing_fee"
        assert "min(processing_fee, amount)" in row["formula"]
    assert _row(table, "owner_share", "owner_share.marketplace_payouts")["remainder_to"] == "seller"


def test_codes(table: dict[str, Any]) -> None:
    codes = {entry["code"]: entry for entry in table["codes"]}
    assert len(codes) == len(table["codes"])
    assert codes["ENTITLEMENT_REQUIRED"]["http_status"] == 402
    assert codes["ENTITLEMENT_UNAVAILABLE"]["http_status"] == 503
    for entry in table["codes"]:
        assert entry["meaning"].strip(), entry["code"]
