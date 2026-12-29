"""Check selected-record workflow launches on their actual registered page."""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath

from factory_app.workflows._shared.generated_ui_contract import (
    jsx_nodes,
    resolve_registered_component_files,
)
from factory_app.workflows.DesignDocs.tools.page_input import PAGE_ANSWER_GUIDANCE, page_record_key


def _page_files(files: dict[str, str]) -> dict[str, str]:
    try:
        manifest = json.loads(files.get("ui/route_manifest.json", "{}"))
    except (TypeError, ValueError):
        return {}
    pages = manifest.get("pages") if isinstance(manifest, dict) else None
    if not isinstance(pages, list):
        return {}
    registered, _ = resolve_registered_component_files(
        files, source_label="Workflow page", registry_paths={"ui/index.js"},
    )
    routes = {}
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("component"), str):
            continue
        paths = registered.get(page["component"], set())
        if len(paths) != 1 or not isinstance(page.get("path"), str):
            continue
        path = next(iter(paths))
        if path not in files:
            path = next((path + ext for ext in (".jsx", ".js", ".tsx", ".ts") if path + ext in files), "")
        if path:
            routes[page["path"]] = path
    return routes


def _literal(node):
    if node is not None and node.type == "string":
        return node.text.decode()[1:-1]
    return None


def _calls_in_loader(function):
    """Only follow immediate calls and invoked local loaders, never event registrations."""
    body = function.child_by_field_name("body")
    params = function.child_by_field_name("parameters")
    if body is None or params is None or params.named_child_count:
        return  # Loader parameters can shadow the component's setter.
    pending = [body]
    local = {}
    while pending:
        node = pending.pop()
        if node.type in {"if_statement", "return_statement", "throw_statement"}:
            return  # A guard may stop the next read.
        if node.type == "call_expression":
            target = node.child_by_field_name("function")
            if target is not None:
                if target.text in local:
                    yield from _calls_in_loader(local[target.text])
                else:
                    yield target.text, node
        elif node.type in {"function_declaration", "variable_declarator"}:
            name = node.child_by_field_name("name")
            value = node.child_by_field_name("value") or node
            if name and value.type in {"function_declaration", "function_expression", "arrow_function"}:
                local[name.text] = value
            elif value.type == "await_expression":
                pending.append(value)
        elif node.type in {"statement_block", "expression_statement", "await_expression", "try_statement",
                           "lexical_declaration", "unary_expression"}:
            pending.extend(reversed(node.named_children))


def _list_setters(function):
    """Match direct replacements from a list response, excluding scalar reads and updater functions."""
    responses = set()
    for target, call in _calls_in_loader(function):
        args = [a for a in call.child_by_field_name("arguments").named_children if a.type != "comment"]
        if (target == b"moduleAction" and len(args) >= 2 and (_literal(args[1]) or "").startswith("list_")
                and call.parent.type == "await_expression" and call.parent.parent.type == "variable_declarator"):
            declaration = call.parent.parent
            responses.add((declaration.parent.parent, declaration.child_by_field_name("name").text))
        if not responses or not args or call.parent.type != "expression_statement":
            continue
        value = args[0]
        if value.type == "binary_expression" and value.child_by_field_name("operator").text in {b"||", b"??"}:
            value = value.child_by_field_name("left")
        if value.type == "call_expression":
            method = value.child_by_field_name("function")
            if method.type != "member_expression" or method.child_by_field_name("property").text != b"find":
                continue
            value = method.child_by_field_name("object")
        if (value.type == "member_expression" and value.child_by_field_name("property").text == b"items"
                and (call.parent.parent, value.child_by_field_name("object").text) in responses):
            yield target


def _reload_cycle(source: str, path: str) -> str | None:
    """Check direct useState feedback. Shared selection hooks can retain equivalent rows."""
    if "moduleAction" not in source or "useEffect" not in source or "useState" not in source:
        return None
    states: dict[tuple[object, bytes], bytes] = {}
    callbacks, effects = {}, []
    for call in jsx_nodes(source, tsx=path.endswith(".tsx"), kinds=("call_expression",)):
        target = call.child_by_field_name("function")
        if not target:
            continue
        hook = target.text.removeprefix(b"React.")
        owner = call.parent
        if owner.type == "variable_declarator":
            name = owner.child_by_field_name("name")
            scope = owner.parent.parent
            if hook == b"useState" and name.type == "array_pattern" and name.named_child_count == 2:
                state, setter = name.named_children
                states[scope, setter.text] = state.text
            if hook != b"useCallback":
                continue
        elif hook == b"useEffect" and owner.type == "expression_statement":
            scope = owner.parent
        else:
            continue
        args = [a for a in call.child_by_field_name("arguments").named_children if a.type != "comment"]
        if len(args) != 2 or args[1].type != "array":
            continue
        deps = [dep.text for dep in args[1].named_children if dep.type == "identifier"]
        if hook == b"useCallback":
            callbacks[scope, name.text] = (args[0], deps)
        else:
            effects.append((scope, args[0], deps))

    for scope, effect, deps in effects:
        invoked = {effect.text} if effect.type == "identifier" else {name for name, _ in _calls_in_loader(effect)}
        loaders = [(effect, deps)]
        loaders.extend(callbacks[scope, name] for name in deps if name in invoked and (scope, name) in callbacks)
        for function, inputs in loaders:
            for setter in _list_setters(function):
                state = states.get((scope, setter))
                if state and state in inputs:
                    return state.decode()
    return None


def _matches_action(node, workflow: str, fields: list[str], row_key: str) -> bool:
    props = {}
    for attr in node.children_by_field_name("attribute"):
        if attr.type != "jsx_attribute" or not attr.named_child_count:
            return False
        key = attr.named_children[0].text
        if key in props:
            return False
        value = attr.named_child(1)
        if value and value.type == "jsx_expression":
            value = value.named_child(0) if value.named_child_count == 1 else None
        props[key] = value
    record = props.get(b"record")
    names = props.get(b"fields")
    if (record is None or record.type not in {"identifier", "member_expression", "subscript_expression"}
            or _literal(props.get(b"recordKeyField")) != row_key
            or names is None or names.type != "array" or _literal(props.get(b"workflow")) != workflow):
        return False
    actual = [_literal(child) for child in names.named_children]
    return len(actual) == len(fields) and set(actual) == set(fields) and not _hidden_on_restore(node, record.text)


def _hidden_on_restore(tag, record: bytes) -> bool:
    """Detect a restored selection behind an independent create/edit switch."""
    node = tag
    modes = set()
    while node and node.type != "statement_block":
        parent = node.parent
        if parent and parent.type in {"ternary_expression", "binary_expression"}:
            condition = None
            if parent.type == "ternary_expression" and node == parent.child_by_field_name("consequence"):
                condition = parent.child_by_field_name("condition")
            if (parent.type == "binary_expression" and parent.child_by_field_name("operator").text == b"&&"
                    and node == parent.child_by_field_name("right")):
                condition = parent.child_by_field_name("left")
            checks = [condition] if condition else []
            while checks:
                test = checks.pop()
                if test.type == "parenthesized_expression":
                    checks.extend(test.named_children)
                    continue
                if test.type != "binary_expression":
                    continue
                op = test.child_by_field_name("operator").text
                right = test.child_by_field_name("right")
                if op == b"===" and _literal(right) == "edit":
                    modes.add(test.child_by_field_name("left").text)
                if op == b"&&":
                    checks.extend(test.named_children)
        node = parent
    if not node or not modes:
        return False
    selected = False
    setters = set()
    for statement in node.named_children:
        if statement.type != "lexical_declaration":
            continue
        for decl in statement.named_children:
            name, value = decl.child_by_field_name("name"), decl.child_by_field_name("value")
            if (not name or name.type != "array_pattern" or name.named_child_count != 2
                    or not value or value.type != "call_expression"):
                continue
            state, setter = name.named_children
            fn = value.child_by_field_name("function").text
            selected |= fn == b"useRecordSelection" and state.text == record
            if (state.text in modes and fn in {b"useState", b"React.useState"}
                    and _literal(value.child_by_field_name("arguments").named_child(0)) == "create"):
                setters.add(setter.text)
    if not selected or not setters:
        return False
    # Leave custom editors with a selection-driven synchronization effect alone.
    for statement in node.named_children:
        if statement.type != "expression_statement" or not statement.named_child_count:
            continue
        call = statement.named_child(0)
        fn = call.child_by_field_name("function")
        if (fn and fn.text.removeprefix(b"React.") in {b"useEffect", b"useLayoutEffect"}
                and record in call.text and any(setter in call.text for setter in setters)):
            return False
    return True


def _record_actions(source: str, path: str, workflow: str, fields: list[str], row_key: str) -> list:
    imported = False
    actions = []
    for node in jsx_nodes(source, tsx=PurePosixPath(path).suffix == ".tsx"):
        if node.type == "import_statement":
            if _literal(node.child_by_field_name("source")) != "@mozaiks/chat-ui":
                continue
            for clause in node.named_children:
                for names in clause.named_children:
                    if names.type == "named_imports":
                        imported |= any(item.text == b"RecordWorkflowAction" for item in names.named_children)
        elif (name := node.child_by_field_name("name")) and name.text == b"RecordWorkflowAction":
            if _matches_action(node, workflow, fields, row_key):
                actions.append(node)
    return actions if imported else []


_MISLEADING_ANSWER_HISTORY = re.compile(
    r"(?:^|[.!?]\s+)(?:(?:the|this|these|your)\s+)?(?:(?:workflow|review|AI)\s+)?"
    r"(?:answer|result|response)s?\s+"
    r"(?:(?:(?:is|are) (?:not|never)|(?:is|are)n['’]t|will not be|won['’]t be) (?:saved|stored|retained)"
    r"|(?:is|are) (?:transient|temporary|ephemeral)(?: (?:review )?evidence)?)"
    r"(?=\s*(?:[.,;!?]|$))",
    re.IGNORECASE,
)


def _misleading_answer_help(action) -> bool:
    """Inspect literal help beside this action, even when the button is conditional."""
    anchor = action.parent if action.type == "jsx_opening_element" else action
    while anchor.parent and anchor.parent.type in {
        "jsx_expression", "ternary_expression", "binary_expression", "parenthesized_expression",
    }:
        anchor = anchor.parent
    if not anchor.parent or anchor.parent.type != "jsx_element":
        return False
    for child in (anchor.prev_named_sibling, anchor.next_named_sibling):
        if child is None:
            continue
        # A later span or expression can qualify the claim, e.g. "to this record".
        if child.type == "jsx_text":
            following = child.next_named_sibling
            if following and following != anchor and following.type != "jsx_closing_element":
                continue
        elif child.type == "jsx_element":
            if child.named_child_count != 3:
                continue
            opening, child, _ = child.named_children
            name = opening.child_by_field_name("name")
            if not name or name.text not in {b"p", b"small", b"span"}:
                continue
        if child.type == "jsx_text" and _MISLEADING_ANSWER_HISTORY.search(" ".join(child.text.decode().split())):
            return True
    return False


def validate_page_workflows(files: dict[str, str], workflows: list[dict]) -> list[dict]:
    bound = [w for w in workflows if w.get("page_input")]
    if not bound:
        return []
    routes = _page_files(files)
    failures = []
    checked_loaders: set[str] = set()
    try:
        data = json.loads(files.get("data/contract.json", "{}"))
    except (TypeError, ValueError):
        data = {}
    for workflow in bound:
        name = workflow["workflow_name"]
        binding = workflow["page_input"]
        route, fields = binding["route"], binding["fields"]
        path = routes.get(route)
        try:
            row_key = page_record_key(workflow, data)
        except (TypeError, ValueError) as error:
            failures.append({
                "test": "workflow_page_input", "path": "data/contract.json",
                "error": str(error), "fix_suggestion": "Restore the approved source collection, fields and record key.",
            })
            continue
        if path and (actions := _record_actions(files[path], path, name, fields, row_key)):
            if any(_misleading_answer_help(action) for action in actions):
                failures.append({
                    "test": "workflow_answer_copy", "path": path,
                    "error": f"The help for {name} misstates whether the last answer can reopen.",
                    "fix_suggestion": f"Correct only the workflow help. Keep any review cautions. {PAGE_ANSWER_GUIDANCE}",
                })
            if path in checked_loaders:
                continue
            checked_loaders.add(path)
            if state := _reload_cycle(files[path], path):
                failures.append({
                    "test": "workflow_page_reload", "path": path,
                    "error": f"The list effect can reload repeatedly because it replaces its own dependency {state}.",
                    "fix_suggestion": "Drive reloads with stable query inputs and scalar keys. "
                                      "Keep returned rows out of effect and loader dependencies.",
                })
            continue
        failures.append({
            "test": "workflow_page_input",
            "path": path or "ui/route_manifest.json",
            "error": f"{route} must show the answer to {name} for the selected {binding['collection']} record.",
            "fix_suggestion": (
                f"Register the page for {route}, import {{ RecordWorkflowAction }} from '@mozaiks/chat-ui' "
                f"and render <RecordWorkflowAction workflow={json.dumps(name)} fields={{{json.dumps(fields)}}} "
                f"record={{selectedRecord}} recordKeyField={json.dumps(row_key)} /> with the saved row. "
                "Keep the key local. A start receipt is not an answer. Show the action on a restored record "
                "without a click. For editable records use useRecordEditor from ../../lib/recordEditor.js "
                "instead of a separate mode initialized to create."
            ),
        })
    return failures
