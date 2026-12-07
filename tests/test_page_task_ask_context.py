"""A page task cannot hand the ask assistant an action its module keeps out of ask context.

Live run 59 (mozaiks#1198, tool lending): a custom route declared
meta.ask_context on an action its module marks ask_context_safe: false, as
every generated read and write is. The page task was accepted, wiring
validation found the entry after assembly, no repair owned it, and the app
loader refused the whole app ("page_schema.ineligible_ask_context").
"""
from __future__ import annotations

import json

import pytest
import yaml

from mozaiksai.core.workflow import task_batches
from mozaiksai.core.workflow.generator_support import page_plan_utils
from mozaiksai.core.workflow.generator_support.page_plan_utils import validate_page_ask_context


def _module(module_id: str, *actions: dict) -> str:
    return yaml.safe_dump({
        "schema_version": "mozaiks.module.v1",
        "module": {"id": module_id, "handler": "backend.handler:Module"},
        "actions": list(actions),
    })


def _action(action_id: str, *, safe: bool, permissions: tuple[str, ...] = ()) -> dict:
    return {"id": action_id, "handler_method": action_id, "description": action_id,
            "ask_context_safe": safe, "permissions": list(permissions)}


# Run 59's shape: generated reads are closed with ask_context_safe: false.
_GENERATED = {
    "modules/tool_catalog/module.yaml": _module(
        "tool_catalog", _action("list_tools", safe=False), _action("create_tool", safe=False),
    ),
}
_WITH_SAFE_READ = {
    **_GENERATED,
    "modules/reservations/module.yaml": _module(
        "reservations",
        _action("my_reservation_summary", safe=True),
        _action("private_report", safe=True, permissions=("reservations.admin",)),
    ),
}


def _routes(*ask_context: dict) -> str:
    return json.dumps({"pages": [{
        "id": "inventory", "path": "/inventory", "component": "InventoryPage",
        "meta": {"ai_context": "The tool inventory.", "ask_context": list(ask_context)},
    }]})


def _context(files: dict[str, str]) -> dict:
    return {"generated_files": dict(files)}


def test_run_59s_route_is_refused_with_the_instruction_to_omit_it():
    with pytest.raises(ValueError) as refused:
        validate_page_ask_context(
            {"ui/route_manifest.json": _routes({"module": "tool_catalog", "action": "list_tools"})},
            context=_context(_GENERATED),
        )

    message = str(refused.value)
    assert "ui/route_manifest.json route '/inventory': meta.ask_context[0]" in message
    assert "ask_context_safe: true and permissions: []" in message
    assert message.endswith("so omit meta.ask_context.")


def test_the_refusal_names_the_actions_that_are_safe():
    with pytest.raises(ValueError) as refused:
        validate_page_ask_context(
            {"ui/route_manifest.json": _routes({"module": "tool_catalog", "action": "list_tools"})},
            context=_context(_WITH_SAFE_READ),
        )

    # An action behind a permission is not offered, even when marked safe.
    assert str(refused.value).endswith(
        "Actions this app marks safe for ask context: reservations/my_reservation_summary. "
        "Name only those, or omit meta.ask_context."
    )


@pytest.mark.parametrize(
    "declaration",
    [{"module": "reservations", "action": "private_report"}, {"module": "tool_catalog"}],
    ids=["behind-a-permission", "malformed"],
)
def test_other_entries_the_loader_refuses_are_refused_here(declaration):
    with pytest.raises(ValueError, match=r"meta\.ask_context"):
        validate_page_ask_context({"ui/route_manifest.json": _routes(declaration)}, context=_context(_WITH_SAFE_READ))


def test_a_schema_page_is_held_to_the_same_rule():
    page = yaml.safe_dump({"name": "Inventory", "meta": {"ask_context": [
        {"module": "tool_catalog", "action": "list_tools"},
    ]}, "sections": []})

    with pytest.raises(ValueError, match=r"^ui/pages/inventory\.yaml: meta\.ask_context\[0\]"):
        validate_page_ask_context({"ui/pages/inventory.yaml": page}, context=_context(_GENERATED))


def test_a_safe_action_and_an_action_this_index_does_not_list_are_accepted():
    files = {"ui/route_manifest.json": _routes(
        {"module": "reservations", "action": "my_reservation_summary"},
        # Unknown here: left to the binding checks rather than guessed at.
        {"module": "pack_module", "action": "summary"},
    )}

    validate_page_ask_context(files, context=_context(_WITH_SAFE_READ))


def test_pages_without_ask_context_do_not_read_module_contracts(monkeypatch):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("the module index was built for a page with no ask_context")

    monkeypatch.setattr(page_plan_utils, "module_action_index_from_context", unexpected)
    route = json.dumps({"pages": [{"id": "inventory", "path": "/inventory", "component": "InventoryPage",
                                   "meta": {"ai_context": "The tool inventory."}}]})

    validate_page_ask_context({"ui/route_manifest.json": route, "ui/pages/custom/Inventory.jsx": "x"},
                              context=_context(_GENERATED))


def test_the_page_task_is_refused_while_it_can_still_correct_it():
    """The check runs on every page task's own files, custom routes included."""
    code_files = [{"filename": "ui/route_manifest.json",
                   "content": _routes({"module": "tool_catalog", "action": "list_tools"})}]

    with pytest.raises(ValueError, match="so omit meta.ask_context"):
        task_batches._normalize_owned_page_files_from_plan(
            code_files, task={"task_id": "inventory_page", "owned_paths": []}, base_context=_context(_GENERATED),
        )
