"""
Pure helper unit tests for:
  factory_app/workflows/AgentGenerator/tools/workflow_converter.py

Covers helpers NOT already tested in test_agentgenerator_workflow_converter.py:

  _safe_path_segment:
    - empty/None → fallback used
    - special chars replaced with hyphens
    - leading/trailing ".-" stripped
    - fallback used when cleaned is empty after strip
    - valid segment preserved
"""
from __future__ import annotations

from factory_app.workflows.AgentGenerator.tools.workflow_converter import _safe_path_segment

# ---------------------------------------------------------------------------
# 1. _safe_path_segment
# ---------------------------------------------------------------------------

class TestSafePathSegment:
    def test_empty_string_uses_fallback(self):
        assert _safe_path_segment("", fallback="default") == "default"

    def test_none_uses_fallback(self):
        assert _safe_path_segment(None, fallback="default") == "default"

    def test_whitespace_only_uses_fallback(self):
        assert _safe_path_segment("   ", fallback="fb") == "fb"

    def test_valid_segment_preserved(self):
        assert _safe_path_segment("my-app", fallback="default") == "my-app"

    def test_special_chars_replaced_with_hyphen(self):
        result = _safe_path_segment("my app/v2", fallback="fb")
        assert " " not in result
        assert "/" not in result

    def test_leading_dots_stripped(self):
        result = _safe_path_segment(".hidden", fallback="fb")
        assert not result.startswith(".")

    def test_trailing_hyphens_stripped(self):
        result = _safe_path_segment("app/", fallback="fb")
        assert not result.endswith("-")

    def test_alphanumeric_underscore_preserved(self):
        result = _safe_path_segment("my_app_v2", fallback="fb")
        assert "my_app_v2" in result

    def test_empty_after_clean_uses_fallback(self):
        # All dots → stripped → empty → fallback
        assert _safe_path_segment("...", fallback="fb") == "fb"
