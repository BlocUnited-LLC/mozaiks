"""tests.import_utils.import_module_directly binds what it loads onto the parent, as a real import does.

#1225's CI (shard 7): test_structured_output_runtime_contracts.py loads
mozaiksai.core.workflow.llm_config with this helper at collection time. The
module was registered in sys.modules but never bound onto the already imported
mozaiksai.core.workflow package, so a later test's
monkeypatch.setattr("mozaiksai.core.workflow.llm_config.get_llm_config", ...)
failed with "module 'mozaiksai.core.workflow' has no attribute 'llm_config'".
"""
from __future__ import annotations

import importlib
import sys

from tests.import_utils import import_module_directly

LEAF = "mozaiksai.core.workflow.outputs.runtime_validation"
PARENT = "mozaiksai.core.workflow.outputs"


def test_a_leaf_loaded_under_an_imported_parent_is_reachable_by_dotted_path(monkeypatch):
    parent = importlib.import_module(PARENT)
    monkeypatch.delitem(sys.modules, LEAF, raising=False)
    monkeypatch.delattr(parent, "runtime_validation", raising=False)

    module = import_module_directly(LEAF)

    assert sys.modules[LEAF] is module
    assert parent.runtime_validation is module
    # The dotted-path lookup monkeypatch performs now resolves to the loaded module.
    monkeypatch.setattr(f"{LEAF}.normalize_json_candidate_text", lambda value: "patched")
    assert module.normalize_json_candidate_text("x") == "patched"


def test_an_already_registered_module_is_returned_unchanged():
    module = importlib.import_module(LEAF)

    assert import_module_directly(LEAF) is module
