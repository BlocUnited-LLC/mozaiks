"""Pure helper unit tests for app_backend_admin_contract.py.

  _required_text:
    - non-empty string → stripped value
    - None → ValueError
    - empty → ValueError
    - whitespace only → ValueError

  _optional_text:
    - None → None
    - empty string → None
    - whitespace only → None
    - non-empty → stripped

  _string_list (admin_contract version):
    - None → []
    - valid list → deduplicated and stripped
    - non-list (not None) → ValueError  ← key difference from projection._string_list
    - duplicates removed
    - whitespace strings excluded
"""
from __future__ import annotations

import pytest

from factory_app.workflows.AppGenerator.tools.app_backend_admin_contract import (
    _optional_text,
    _required_text,
    _string_list,
)

# ---------------------------------------------------------------------------
# _required_text (admin_contract.py)
# ---------------------------------------------------------------------------

class TestRequiredTextAdminContract:
    def test_non_empty_string_returned(self):
        assert _required_text("billing", field_name="id") == "billing"

    def test_strips_whitespace(self):
        assert _required_text("  billing  ", field_name="id") == "billing"

    def test_none_raises(self):
        with pytest.raises(ValueError):
            _required_text(None, field_name="id")

    def test_empty_string_raises(self):
        with pytest.raises(ValueError):
            _required_text("", field_name="id")

    def test_whitespace_only_raises(self):
        with pytest.raises(ValueError):
            _required_text("   ", field_name="id")


# ---------------------------------------------------------------------------
# _optional_text (admin_contract.py)
# ---------------------------------------------------------------------------

class TestOptionalTextAdminContract:
    def test_none_returns_none(self):
        assert _optional_text(None) is None

    def test_empty_string_returns_none(self):
        assert _optional_text("") is None

    def test_whitespace_only_returns_none(self):
        assert _optional_text("   ") is None

    def test_non_empty_returned(self):
        assert _optional_text("my description") == "my description"

    def test_strips_whitespace(self):
        assert _optional_text("  hello  ") == "hello"


# ---------------------------------------------------------------------------
# _string_list (admin_contract.py — raises on non-list)
# ---------------------------------------------------------------------------

class TestStringListAdminContract:
    def test_none_returns_empty(self):
        assert _string_list(None) == []

    def test_valid_list_returned(self):
        result = _string_list(["ops.read", "ops.write"])
        assert result == ["ops.read", "ops.write"]

    def test_non_list_raises_value_error(self):
        # Key difference from projection._string_list which returns []
        with pytest.raises(ValueError, match="must be a list"):
            _string_list("not_a_list")

    def test_duplicates_removed(self):
        result = _string_list(["ops.read", "ops.read", "ops.write"])
        assert result.count("ops.read") == 1

    def test_whitespace_stripped(self):
        result = _string_list(["  ops.read  "])
        assert result == ["ops.read"]

    def test_empty_strings_excluded(self):
        result = _string_list(["ops.read", "  ", "ops.write"])
        assert "  " not in result
        assert "ops.read" in result
        assert "ops.write" in result

    def test_order_preserved(self):
        result = _string_list(["c", "a", "b"])
        assert result == ["c", "a", "b"]

    def test_empty_list_returns_empty(self):
        assert _string_list([]) == []
