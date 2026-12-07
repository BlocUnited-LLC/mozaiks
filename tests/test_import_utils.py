"""tests.import_utils.import_module_directly binds what it loads onto the parent, as a real import does.

#1225's CI (shard 7): test_structured_output_runtime_contracts.py loads
mozaiksai.core.workflow.llm_config with this helper at collection time. The
module was registered in sys.modules but never bound onto the already imported
mozaiksai.core.workflow package, so a later test's
monkeypatch.setattr("mozaiksai.core.workflow.llm_config.get_llm_config", ...)
failed with "module 'mozaiksai.core.workflow' has no attribute 'llm_config'".
"""
from __future__ import annotations

import contextlib
import importlib
import sys

import pytest

from tests.import_utils import import_module_directly

LEAF = "mozaiksai.core.workflow.outputs.runtime_validation"
PARENT = "mozaiksai.core.workflow.outputs"
CHILD = "runtime_validation"
_ABSENT = object()


@contextlib.contextmanager
def _leaf_unloaded():
    """The leaf unregistered and unbound, then both restored exactly as they were.

    monkeypatch's raising=False deletions record nothing when the entry is
    absent, which would leave a freshly loaded module behind (Codex review of
    #1226), so the state is saved and restored here, present or absent.
    """
    parent = importlib.import_module(PARENT)
    saved_module = sys.modules.pop(LEAF, _ABSENT)
    saved_attr = vars(parent).pop(CHILD, _ABSENT)
    try:
        yield parent
    finally:
        if saved_module is _ABSENT:
            sys.modules.pop(LEAF, None)
        else:
            sys.modules[LEAF] = saved_module
        if saved_attr is _ABSENT:
            vars(parent).pop(CHILD, None)
        else:
            setattr(parent, CHILD, saved_attr)


@pytest.fixture
def unloaded_leaf():
    with _leaf_unloaded() as parent:
        yield parent


def test_a_leaf_loaded_under_an_imported_parent_is_reachable_by_dotted_path(unloaded_leaf, monkeypatch):
    parent = unloaded_leaf

    module = import_module_directly(LEAF)

    assert sys.modules[LEAF] is module
    assert parent.runtime_validation is module
    # The dotted-path lookup monkeypatch performs now resolves to the loaded module.
    monkeypatch.setattr(f"{LEAF}.normalize_json_candidate_text", lambda value: "patched")
    assert module.normalize_json_candidate_text("x") == "patched"


def test_an_already_registered_module_is_returned_unchanged():
    module = importlib.import_module(LEAF)

    assert import_module_directly(LEAF) is module


def test_a_leaf_that_was_absent_is_absent_again_after_the_test():
    # The outer block makes the leaf absent and restores the process's real
    # state at the end; the inner block is the state a test sees.
    with _leaf_unloaded() as parent:
        with _leaf_unloaded():
            import_module_directly(LEAF)
            assert sys.modules[LEAF] is getattr(parent, CHILD)
        assert LEAF not in sys.modules
        assert CHILD not in vars(parent)
