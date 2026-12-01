"""
Event serialization and app_ids pure-function unit tests.

Covers:
  event_serialization.serialize_event_content:
    - None passthrough
    - str/int/float/bool passthrough
    - Enum → value recursed
    - dict recursion
    - list recursion
    - model with model_dump
    - object with __dict__
    - tuple converted to list
    - set converted to list

  app_ids.normalize_app_id:
    - None returns None
    - empty string returns None
    - whitespace-only returns None
    - str strips whitespace
    - non-str converts to str

  app_ids.coalesce_app_id:
    - delegates to normalize_app_id

  app_ids.build_app_scope_filter:
    - valid app_id returns {"app_id": value}
    - empty/None returns {"app_id": "__invalid__"}

  app_ids.dual_write_app_scope:
    - sets app_id on doc
    - empty app_id does not modify doc
"""
from __future__ import annotations

from enum import Enum

import pytest

from mozaiksai.core.events.event_serialization import (
    serialize_event_content,
)
from mozaiksai.core.multitenant.app_ids import (
    build_app_scope_filter,
    coalesce_app_id,
    dual_write_app_scope,
    normalize_app_id,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _Color(Enum):
    RED = "red"
    BLUE = "blue"


class _SimpleModel:
    """Simulate a Pydantic-like model with model_dump."""
    def __init__(self, data: dict):
        self._data = data

    def model_dump(self) -> dict:
        return self._data


# ---------------------------------------------------------------------------
# 2. serialize_event_content
# ---------------------------------------------------------------------------

class TestSerializeEventContent:
    def test_none_passthrough(self):
        assert serialize_event_content(None) is None

    def test_str_passthrough(self):
        assert serialize_event_content("hello") == "hello"

    def test_int_passthrough(self):
        assert serialize_event_content(42) == 42

    def test_float_passthrough(self):
        assert serialize_event_content(3.14) == 3.14

    def test_bool_passthrough(self):
        assert serialize_event_content(True) is True

    def test_enum_to_value(self):
        result = serialize_event_content(_Color.RED)
        assert result == "red"

    def test_nested_enum_in_dict(self):
        result = serialize_event_content({"color": _Color.BLUE})
        assert result == {"color": "blue"}

    def test_dict_recursion(self):
        result = serialize_event_content({"a": 1, "b": "two"})
        assert result == {"a": 1, "b": "two"}

    def test_list_recursion(self):
        result = serialize_event_content([1, "two", _Color.RED])
        assert result == [1, "two", "red"]

    def test_tuple_converted_to_list(self):
        result = serialize_event_content((1, 2, 3))
        assert result == [1, 2, 3]

    def test_model_with_model_dump(self):
        model = _SimpleModel({"key": "value"})
        result = serialize_event_content(model)
        assert result == {"key": "value"}

    def test_object_with_dict_attr(self):
        class _Obj:
            def __init__(self):
                self.x = 1
                self.y = 2

        result = serialize_event_content(_Obj())
        assert result == {"x": 1, "y": 2}

    def test_set_converted_to_list(self):
        result = serialize_event_content({42})
        assert isinstance(result, list)
        assert result == [42]

    def test_empty_dict(self):
        assert serialize_event_content({}) == {}

    def test_empty_list(self):
        assert serialize_event_content([]) == []


# ---------------------------------------------------------------------------
# 4. normalize_app_id
# ---------------------------------------------------------------------------

class TestNormalizeAppId:
    def test_none_returns_none(self):
        assert normalize_app_id(None) is None

    def test_empty_string_returns_none(self):
        assert normalize_app_id("") is None

    def test_whitespace_only_returns_none(self):
        assert normalize_app_id("   ") is None

    def test_str_stripped(self):
        assert normalize_app_id("  my-app  ") == "my-app"

    def test_clean_str_unchanged(self):
        assert normalize_app_id("my-app") == "my-app"

    def test_non_str_converted(self):
        result = normalize_app_id(12345)
        assert result == "12345"

    def test_bool_false_returns_none(self):
        assert normalize_app_id(False) is None

    def test_bool_true_returns_none(self):
        assert normalize_app_id(True) is None

    def test_bool_does_not_leak_into_scope_filter(self):
        assert build_app_scope_filter(False) == {"app_id": "__invalid__"}


# ---------------------------------------------------------------------------
# 5. coalesce_app_id
# ---------------------------------------------------------------------------

class TestCoalesceAppId:
    def test_delegates_normalize_for_none(self):
        assert coalesce_app_id(app_id=None) is None

    def test_delegates_normalize_for_valid(self):
        assert coalesce_app_id(app_id="  app-x  ") == "app-x"

    def test_delegates_normalize_for_empty(self):
        assert coalesce_app_id(app_id="") is None


# ---------------------------------------------------------------------------
# 6. build_app_scope_filter
# ---------------------------------------------------------------------------

class TestBuildAppScopeFilter:
    def test_valid_app_id_returns_filter(self):
        result = build_app_scope_filter("my-app")
        assert result == {"app_id": "my-app"}

    def test_strips_whitespace(self):
        result = build_app_scope_filter("  my-app  ")
        assert result == {"app_id": "my-app"}

    def test_empty_string_returns_invalid(self):
        result = build_app_scope_filter("")
        assert result == {"app_id": "__invalid__"}

    def test_whitespace_only_returns_invalid(self):
        result = build_app_scope_filter("   ")
        assert result == {"app_id": "__invalid__"}


# ---------------------------------------------------------------------------
# 7. dual_write_app_scope
# ---------------------------------------------------------------------------

class TestDualWriteAppScope:
    def test_sets_app_id_on_doc(self):
        doc: dict = {}
        result = dual_write_app_scope(doc, "my-app")
        assert result["app_id"] == "my-app"

    def test_returns_same_doc_object(self):
        doc: dict = {"existing": True}
        result = dual_write_app_scope(doc, "my-app")
        assert result is doc

    def test_empty_app_id_is_refused_rather_than_written_untagged(self):
        # Contract change: this previously returned the doc untagged. An
        # untagged doc is invisible to every tenant filter and visible to any
        # query that omits one, so the write now fails closed like the read.
        doc: dict = {"key": "val"}
        with pytest.raises(ValueError):
            dual_write_app_scope(doc, "")
        assert "app_id" not in doc

    def test_whitespace_app_id_is_refused_rather_than_written_untagged(self):
        doc: dict = {}
        with pytest.raises(ValueError):
            dual_write_app_scope(doc, "   ")
        assert "app_id" not in doc

    def test_strips_whitespace_before_writing(self):
        doc: dict = {}
        dual_write_app_scope(doc, "  stripped-app  ")
        assert doc["app_id"] == "stripped-app"
