"""Check request scope, record preconditions and returned identity in direct custom-page calls."""
from __future__ import annotations

from factory_app.workflows._shared.generated_ui_contract import jsx_nodes
from mozaiksai.core.runtime.persistence.collection_writes import EXPECTED_UPDATED_AT
from mozaiksai.core.workflow.generator_support.module_action_inventory import ModuleActionIndex


def versioned_actions(modules: ModuleActionIndex) -> set[tuple[str, str]]:
    return {
        (module, name) for module, actions in modules.items() for name, action in actions.items()
        if isinstance(schema := action.get("input_schema"), dict)
        and EXPECTED_UPDATED_AT in (schema.get("required") or ())
    }


def _exposes_version(payload) -> bool:
    # Indirect payloads are checked by the executor. Do not guess through a spread.
    if payload is None or payload.type in {"null", "undefined"}:
        return False
    if payload.type != "object":
        return True
    # JavaScript uses the final assignment, including explicit overrides of a spread.
    for field in reversed(payload.named_children):
        if field.type == "spread_element":
            return True
        key = field.child_by_field_name("key") or field
        if key.text.decode().strip("'\"") == EXPECTED_UPDATED_AT:
            value = field.child_by_field_name("value")
            return value is None or (
                value.type not in {"null", "undefined", "string", "number", "true", "false"}
                and value.text != b"undefined"
            )
    return False


def _member_path(node) -> tuple[bytes, ...]:
    """Resolve literal dot access, including optional chaining."""
    parts = []
    while node and node.type == "member_expression":
        key = node.child_by_field_name("property")
        if not key:
            return ()
        parts.append(key.text)
        node = node.child_by_field_name("object")
    return (node.text, *reversed(parts)) if node and node.type == "identifier" else ()


def _rejected_path(node) -> tuple[bytes, ...]:
    """Recognize only a direct negated member check with an immediate throw."""
    condition = node.child_by_field_name("condition")
    test = condition.named_child(0) if condition else None
    failure = node.child_by_field_name("consequence")
    if failure and failure.type == "statement_block":
        failure = next((child for child in failure.named_children if child.type != "comment"), None)
    if (not failure or failure.type != "throw_statement" or not test or test.type != "unary_expression"
            or test.child_by_field_name("operator").text != b"!"):
        return ()
    return _member_path(test.child_by_field_name("argument"))


def _undeclared_item_id(call, fields: dict) -> str | None:
    """Check consecutive direct guards on this response, stopping at other control flow."""
    awaited = call.parent
    if awaited.type != "await_expression" or awaited.parent.type != "variable_declarator":
        return None
    statement = awaited.parent.parent
    name = awaited.parent.child_by_field_name("name")
    if (not name or name.type != "identifier" or statement.type != "lexical_declaration"
            or statement.child(0).text != b"const"):
        return None
    items: set[tuple[bytes, ...]] = {(name.text, b"item")}
    # Follow immediate local item aliases, never transformed rows or different scopes.
    node = statement.next_named_sibling
    while node and node.type in {"comment", "lexical_declaration", "if_statement"}:
        if node.type == "lexical_declaration" and node.child(0).text == b"const":
            for binding in node.named_children:
                alias = binding.child_by_field_name("name")
                if alias and alias.type == "identifier" and _member_path(binding.child_by_field_name("value")) in items:
                    items.add((alias.text,))
        elif node.type == "if_statement":
            path = _rejected_path(node)
            if not path:
                break
            if path[:-1] in items and (path[-1] == b"id" or path[-1].endswith(b"_id")):
                key = path[-1].decode()
                if key not in fields:
                    return key
            if node.child_by_field_name("alternative"):
                break
        node = node.next_named_sibling
    return None


def _expression(node):
    while node and node.type in {"parenthesized_expression", "as_expression", "satisfies_expression"}:
        node = next((child for child in node.named_children if child.type != "comment"), None)
    return node


def _invalid_scope_key(scope) -> str | None:
    """Match moduleApi.js for explicit keys. Only the runtime can inspect dynamic values."""
    scope = _expression(scope)
    if not scope or scope.type != "object":
        return None
    for field in scope.named_children:
        key = field.child_by_field_name("key") or field
        computed = key.type == "computed_property_name"
        if computed:
            key = next((child for child in key.named_children if child.type != "comment"), None)
            if not key or key.type != "string":
                continue
        if key.type not in {"property_identifier", "shorthand_property_identifier", "string"}:
            continue
        name: str = key.text.decode()
        if "\\" in name:
            continue
        if key.type == "string":
            name = name[1:-1]
        # A literal prototype setter creates no own entry for Object.entries.
        if name == "__proto__" and field.type == "pair" and not computed:
            continue
        if name not in {"tenant_id", "workspace_id"}:
            return name
    return None


def named_imports(node, module: bytes, member: bytes):
    source = node.child_by_field_name("source")
    if not source or source.text[1:-1] != module:
        return
    for clause in node.named_children:
        for names in clause.named_children:
            if names.type != "named_imports":
                continue
            for item in names.named_children:
                name = item.child_by_field_name("name")
                if name and name.text == member:
                    yield (item.child_by_field_name("alias") or name).text


def _binding_names(node):
    """Walk JS/TS binding patterns without mistaking keys, types or defaults for names."""
    if node.type in {"identifier", "type_identifier", "shorthand_property_identifier_pattern"}:
        yield node.text
    elif node.type in {"array_pattern", "object_pattern", "formal_parameters", "rest_pattern"}:
        for item in node.named_children:
            yield from _binding_names(item)
    elif child := (node.child_by_field_name("pattern") or node.child_by_field_name("left")
                   or node.child_by_field_name("value")):
        yield from _binding_names(child)


def _literal_target(node):
    if not node:
        return None
    if node.type == "string" or (node.type == "template_string" and not any(
        child.type == "template_substitution" for child in node.named_children
    )):
        return node.text.decode()[1:-1]
    return None


def _compact_target(node) -> bool:
    """Recognize a pair separator in the result, never inside a call or condition."""
    node = _expression(node)
    if not node:
        return False
    if node.type in {"template_string", "string"}:
        return any(c.type == "string_fragment" and b"/" in c.text for c in node.named_children)
    if node.type == "binary_expression" and node.child_by_field_name("operator").text == b"+":
        return any(_compact_target(node.child_by_field_name(field)) for field in ("left", "right"))
    if node.type == "ternary_expression":
        return any(_compact_target(node.child_by_field_name(field)) for field in ("consequence", "alternative"))
    return False


_FUNCTION_SCOPES = {
    "program", "function_declaration", "function_expression", "arrow_function", "method_definition",
    "generator_function", "generator_function_declaration", "class_static_block",
}
_LEXICAL_SCOPES = _FUNCTION_SCOPES | {"statement_block", "for_statement", "for_in_statement", "switch_body"}


def _local_bindings(node):
    """Index declarations at their owning scope, including hoisted var and loop bindings."""
    scope = node
    owners = None
    value = None
    if node.type == "formal_parameters":
        pattern = node
        scope = node.parent
    elif node.type in {"arrow_function", "catch_clause"}:
        pattern = node.child_by_field_name("parameter")
    elif node.type == "for_in_statement":
        pattern = node.child_by_field_name("left")
        kind = node.child_by_field_name("kind")
        if not kind:
            return
        if kind.text == b"var":
            owners = _FUNCTION_SCOPES
    else:
        pattern = node.child_by_field_name("name")
        if node.type.endswith("_declaration") or node.type == "variable_declarator":
            owners = _FUNCTION_SCOPES if node.parent.type == "variable_declaration" else _LEXICAL_SCOPES
            scope = node.parent
        if node.type == "function_declaration":
            value = node
        elif node.type == "variable_declarator" and pattern and node.parent.child(0).text == b"const":
            value = node.child_by_field_name("value") if pattern.type == "identifier" else pattern
    while owners and scope and scope.type not in owners:
        scope = scope.parent
    if pattern and scope:
        for name in _binding_names(pattern):
            yield (scope, name), value


def _preceding_guards(call):
    """Look at direct, earlier siblings only, up to the enclosing handler."""
    parent = call.parent
    while parent and parent.type not in _FUNCTION_SCOPES:
        if parent.type == "statement_block":
            for check in parent.named_children:
                if check.start_byte >= call.start_byte:
                    break
                if check.type == "if_statement" and not check.child_by_field_name("alternative"):
                    yield check
        parent = parent.parent


def _paired_guards(call):
    """Yield both operands of an early 'if (!a || !b) return'."""
    for check in _preceding_guards(call):
        exit_statement = check.child_by_field_name("consequence")
        if exit_statement and exit_statement.type == "statement_block":
            exit_statement = next((c for c in exit_statement.named_children if c.type != "comment"), None)
        if not exit_statement or exit_statement.type != "return_statement":
            continue
        condition = _expression(check.child_by_field_name("condition"))
        if not condition or condition.type != "binary_expression" or condition.child_by_field_name("operator").text != b"||":
            continue
        guards = [_expression(test.child_by_field_name("argument")) for test in condition.named_children
                  if test.type == "unary_expression" and test.child_by_field_name("operator").text == b"!"]
        if len(guards) == 2 and all(node and node.type == "identifier" for node in guards):
            yield guards


class PageBindings:
    """Resolve direct calls and their controlling JSX against the same local declarations."""

    def __init__(self, path: str, source: str):
        self.imports: set[bytes] = set()
        self.editors: set[bytes] = set()
        self.states: set[bytes] = set()
        self.buttons: set[bytes] = set()
        self.bindings = {}
        self.calls = []
        self.tags = []
        for node in jsx_nodes(source, tsx=path.endswith((".ts", ".tsx")), kinds=(
            "import_statement", "variable_declarator", "call_expression", "formal_parameters",
            "function_declaration", "arrow_function", "catch_clause", "function_expression",
            "class_declaration", "generator_function_declaration", "generator_function", "class", "for_in_statement",
            "jsx_self_closing_element", "jsx_opening_element",
        )):
            if node.type == "import_statement":
                self.imports.update(named_imports(node, b"../../lib/moduleApi.js", b"moduleAction"))
                self.editors.update(named_imports(node, b"../../lib/recordEditor.js", b"useRecordEditor"))
                self.states.update(named_imports(node, b"react", b"useState"))
                self.buttons.update(named_imports(node, b"@mozaiks/chat-ui/ui", b"Button"))
            elif node.type == "call_expression":
                self.calls.append(node)
            elif node.type.startswith("jsx_"):
                self.tags.append(node)
            else:
                self.bindings.update(_local_bindings(node))

    def resolve(self, node):
        node = _expression(node)
        if node and node.type == "identifier":
            scope = node.parent
            while scope:
                key = scope, node.text
                if key in self.bindings:
                    return _expression(self.bindings[key])
                scope = scope.parent
        return node

    def module_calls(self):
        for call in self.calls:
            callee = _expression(call.child_by_field_name("function"))
            if (not callee or (callee.text != b"moduleAction" and callee.text not in self.imports)
                    or self.resolve(callee) != callee):
                continue
            args = [arg for arg in call.child_by_field_name("arguments").named_children if arg.type != "comment"]
            if args:
                target = self.resolve(args[0])
                module = _literal_target(target)
                action = _literal_target(self.resolve(args[1])) if len(args) >= 2 else None
                compact = "/" in module if module is not None else _compact_target(target)
                # A referenced const can identify an uncompiled pair, but only a literal may be rewritten.
                if compact and target != _expression(args[0]):
                    module = None
                yield call, args, callee.text in self.imports, module, action, compact

    def inert_button(self):
        for tag in self.tags:
            name = tag.child_by_field_name("name")
            if not name or name.text not in self.buttons or self.resolve(name) != name:
                continue
            attrs = tag.children_by_field_name("attribute")
            if any(attr.type != "jsx_attribute" for attr in attrs):
                continue  # A spread may already provide onClick.
            props = {attr.named_child(0).text: attr for attr in attrs if attr.named_child_count}
            if b"action" not in props or b"onClick" in props or b"asChild" in props:
                continue
            kind = props.get(b"type")
            if kind and kind.named_child_count == 2:
                kind = kind.named_child(1)
                if kind.type == "jsx_expression":
                    kind = next((c for c in kind.named_children if c.type != "comment"), None)
            if _literal_target(self.resolve(kind)) != "submit":
                return name
        return None

    def _hook(self, pattern, imports):
        value = pattern.parent.child_by_field_name("value")
        if value and value.type == "call_expression":
            name = value.child_by_field_name("function")
            if name and name.text in imports and self.resolve(name) == name:
                return value
        return None

    def _setter_sites(self, pattern, setter):
        """A separate confirmation setter or restore effect is not a manual selection mirror."""
        return {call.parent.parent for call in self.calls if (fn := call.child_by_field_name("function"))
                and fn.text == setter and self.resolve(fn) == pattern}

    def _captures_selection(self, sites, editor, selected, setter):
        """A confirmation handler may explicitly open the restored row before submission."""
        handlers = set()
        for block in sites:
            while block and block.type not in _FUNCTION_SCOPES:
                block = block.parent
            handlers.add(block)
        for call in self.calls:
            fn = call.child_by_field_name("function")
            resolved = self.resolve(fn)
            if resolved not in handlers and not (resolved == editor and fn.text == setter):
                continue
            if any(arg.text == selected and self.resolve(arg) == editor
                   for arg in call.child_by_field_name("arguments").named_children):
                return True
        return False

    def blocked_restoration(self, call, payload):
        """An editor restores the row but cannot populate a second null-initialized version guard."""
        if not self.editors or not self.states or payload.type != "object":
            return False
        version = next((f.child_by_field_name("value") for f in reversed(payload.named_children)
                        if f.type == "spread_element" or
                        (f.child_by_field_name("key") or f).text.strip(b"'\"") == EXPECTED_UPDATED_AT.encode()), None)
        if not version or _member_path(version)[1:] != (b"updated_at",):
            return False
        target = version.child_by_field_name("object")
        binding = self.resolve(target)
        if binding and binding.type == "object" and binding.named_child_count == 1:
            spread = binding.named_child(0)
            if spread.type == "spread_element":
                target = spread.named_child(0)
                binding = self.resolve(target)
        if (not binding or binding.type != "array_pattern" or binding.named_child_count != 2
                or binding.named_child(0).text != target.text):
            return False
        state = self._hook(binding, self.states)
        if not state or not any(arg.type == "null" for arg in state.child_by_field_name("arguments").named_children):
            return False
        for first, second in _paired_guards(call):
            other, selected = (first, second) if first.text == target.text else (second, first)
            if other.text != target.text or self.resolve(other) != binding:
                continue
            editor = self.resolve(selected)
            if not editor or editor.type != "object_pattern" or not self._hook(editor, self.editors):
                continue
            names = {(field.child_by_field_name("key") or field).text: (field.child_by_field_name("value") or field).text
                     for field in editor.named_children}
            if names.get(b"selectedRecord") == selected.text and b"setSelectedRecord" in names:
                targets = self._setter_sites(binding, binding.named_child(1).text)
                setter = names[b"setSelectedRecord"]
                return (bool(targets) and targets <= self._setter_sites(editor, setter)
                        and not self._captures_selection(targets, editor, selected.text, setter))
        return False


def check_record_calls(
    files: dict[str, str], modules: ModuleActionIndex, *, guarded: set[tuple[str, str]] | None = None,
) -> list[dict[str, str]]:
    """Check statically identified moduleAction calls. Runtime owns the atomic check."""
    failures: list[dict[str, str]] = []
    if guarded is None:
        guarded = versioned_actions(modules)
    for path, source in sorted(files.items()):
        if not path.startswith("ui/pages/custom/") or ("moduleAction" not in source and "Button" not in source):
            continue
        page = PageBindings(path, source)
        if button := page.inert_button():
            failures.append({
                "test": "page_button_handler", "path": path,
                "error": f"{path}:{button.start_point[0]+1} shared React Button ignores the action prop.",
                "fix_suggestion": "Pass callbacks to onClick on shared React buttons. Preserve form submit handlers.",
            })
        for call, args, imported, module, action, compact in page.module_calls():
            if compact:
                failures.append({
                    "test": "page_module_binding", "path": path,
                    "error": f"{path}:{call.start_point[0]+1} contains an uncompiled module/action reference.",
                    "fix_suggestion": "Readmit the custom page with its approved HTTP inventory and named moduleAction import.",
                })
                continue
            if not module or not action:
                continue
            contract = modules.get(module, {}).get(action)
            if imported and (contract is None or contract.get("api_surface") in {"internal", "admin_internal"}):
                failures.append({
                    "test": "page_module_binding", "path": path,
                    "error": f"{path}:{call.start_point[0]+1} {module}/{action} is not an approved HTTP action.",
                    "fix_suggestion": "Use a declared HTTP action from the approved inventory.",
                })
                continue
            if (len(args) >= 4 and action in modules.get(module, {})
                    and not any(arg.type == "spread_element" for arg in args[:3])
                    and (invalid := _invalid_scope_key(args[3])) is not None):
                failures.append({
                    "test": "page_module_scope", "path": path,
                    "error": f"{path}:{call.start_point[0]+1} {module}.{action} has invalid request scope key {invalid!r}.",
                    "fix_suggestion": "Use moduleAction(moduleId, actionId, input, {}, options) for unscoped calls. "
                                      "Only tenant_id and workspace_id belong in argument four. Keep upgradePrompt "
                                      "and signal in argument five.",
                })
            schema = modules.get(module, {}).get(action, {}).get("output_schema")
            props = schema.get("properties") if isinstance(schema, dict) else None
            item = props.get("item") if isinstance(props, dict) else None
            fields = item.get("properties") if isinstance(item, dict) else None
            if isinstance(fields, dict) and fields and (key := _undeclared_item_id(call, fields)):
                failures.append({
                    "test": "page_record_response", "path": path,
                    "error": f"{path}:{call.start_point[0]+1} {module}.{action} does not declare item.{key}.",
                    "fix_suggestion": "Use the saved record key declared in this action's item response, "
                                      "or refresh the list instead of rejecting a successful write.",
                })
            if (module, action) not in guarded:
                continue
            if imported and len(args) >= 3 and page.blocked_restoration(call, args[2]):
                failures.append({
                    "test": "page_record_restore", "path": path,
                    "error": f"{path}:{call.start_point[0]+1} {module}.{action} requires a second edit target after refresh.",
                    "fix_suggestion": "Use the ID and updated_at of useRecordEditor's selectedRecord directly. "
                                      "It pins the reviewed row on first edit. Remove the duplicate state and guard.",
                })
            if _exposes_version(args[2] if len(args) > 2 else None):
                continue
            failures.append({
                "test": "page_record_version", "path": path,
                "error": f"{path}:{call.start_point[0]+1} {module}.{action} needs the reviewed record's {EXPECTED_UPDATED_AT}.",
                "fix_suggestion": "Send the displayed updated_at with its ID. Freeze both at edit start. "
                                  "On conflict keep the draft and require review before retry.",
            })
    return failures
