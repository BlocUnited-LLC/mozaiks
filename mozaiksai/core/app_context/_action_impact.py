"""Trace a single backend body edit through indexed calls to its declared action."""

from __future__ import annotations

import ast
import re
from typing import NamedTuple

import yaml

from .context_graph import context_graph_file_node_id
from .indexer import AppContextIndex
from .models import GraphEdgeType, GraphNodeType


class ActionImpact(NamedTuple):
    endpoint: str
    action_node_id: str
    filtered: bool


def _definitions(tree: ast.Module) -> dict[str, ast.AsyncFunctionDef]:
    definitions: dict[str, ast.AsyncFunctionDef] = {}
    scopes = [("", tree.body)] + [(n.name + ".", n.body) for n in tree.body if isinstance(n, ast.ClassDef)]
    for prefix, body in scopes:
        names = set()
        for node in body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in names:
                    raise ValueError("Ambiguous definition")
                names.add(node.name)
            if isinstance(node, ast.AsyncFunctionDef):
                definitions[prefix + node.name] = node
    return definitions


def _body_edit(before: ast.Module, after: ast.Module) -> tuple[str, bool] | None:
    old, new = _definitions(before), _definitions(after)
    if old.keys() != new.keys():
        return None
    changed = [name for name in old if ast.dump(old[name]) != ast.dump(new[name])]
    if len(changed) != 1:
        return None
    name, = changed
    a, b = old[name], new[name]
    # Compare the entire module except this function's statements. Changes to
    # imports, signatures, decorators and other definitions keep page coverage.
    body = b.body
    b.body = a.body
    same = ast.dump(before) == ast.dump(after)
    b.body = body
    if not same or a.decorator_list:
        return None
    return name, _filter_edit(a, b)


def _filter_edit(before: ast.AsyncFunctionDef, after: ast.AsyncFunctionDef) -> bool:
    """Only the value assigned inside an existing positive search guard changed."""
    for i, stmt in enumerate(after.body):
        if not isinstance(stmt, ast.If) or stmt.orelse or len(stmt.body) != 1:
            continue
        guard = stmt.test
        if isinstance(guard, ast.BoolOp) and isinstance(guard.op, ast.And):
            guard = guard.values[0]
        assign = stmt.body[0]
        if (not isinstance(guard, ast.Name) or guard.id != "search"
                or not isinstance(assign, ast.Assign) or len(assign.targets) != 1
                or not isinstance(assign.targets[0], ast.Subscript)):
            continue
        # Mask only the right-hand side. New bindings could change the scope
        # of names outside the branch, even when the filter is empty.
        if i >= len(before.body) or not isinstance(prior := before.body[i], ast.If):
            continue
        if not prior.body or not isinstance(old := prior.body[0], ast.Assign):
            continue
        value = assign.value
        if any(isinstance(n, (ast.NamedExpr, ast.Yield, ast.YieldFrom))
               for expr in (old.value, value) for n in ast.walk(expr)):
            continue
        assign.value = old.value
        same = ast.dump(before) == ast.dump(after)
        assign.value = value
        if same:
            return True
    return False


def _forwards_search(caller: ast.AsyncFunctionDef, callee: ast.AsyncFunctionDef) -> bool:
    """Prove an unmodified argument, including the generated **params handler."""
    calls = [n for n in ast.walk(caller) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == callee.name]
    if len(calls) != 1:
        return False
    call, = calls
    positional = [a.arg for a in callee.args.posonlyargs + callee.args.args]
    values = [kw.value for kw in call.keywords if kw.arg == "search"]
    if "search" in positional:
        i = positional.index("search")
        values.extend(call.args[i:i + 1])
    elif not any(a.arg == "search" for a in callee.args.kwonlyargs):
        return False
    if len(values) != 1 or any(kw.arg is None for kw in call.keywords) or any(isinstance(v, ast.Starred) for v in call.args):
        return False
    value, = values
    if isinstance(value, ast.Name) and value.id == "search":
        return any(a.arg == "search" for a in caller.args.args + caller.args.kwonlyargs)
    kw = caller.args.kwarg
    return bool(kw and isinstance(value, ast.Subscript) and isinstance(value.value, ast.Name)
                and value.value.id == kw.arg and isinstance(value.slice, ast.Constant)
                and value.slice.value == "search" and not any(
                    isinstance(n, ast.Name) and n.id == kw.arg and not (
                        isinstance(parent, ast.Subscript) and parent.value is n and isinstance(parent.ctx, ast.Load)
                    )
                    for parent in ast.walk(caller) for n in ast.iter_child_nodes(parent)
                ))


def _handler_class(tree: ast.Module, entrypoint: str, inherited: bool, method: str) -> str:
    if not entrypoint.startswith("backend.handler:"):
        raise ValueError("Nonstandard handler")
    name = entrypoint.removeprefix("backend.handler:")
    handler, = [c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == name]
    if handler.decorator_list or handler.keywords:
        raise ValueError("Custom handler dispatch")
    if not inherited:
        return name
    if any((isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == method)
           or (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id == method)
           for n in ast.walk(handler)):
        raise ValueError("Shadowed base method")
    base, = handler.bases
    if not isinstance(base, ast.Name) or not any(
        isinstance(n, ast.ImportFrom) and n.level == 1 and n.module == "base_handler"
        and any(a.name == base.id and not a.asname for a in n.names) for n in tree.body
    ):
        raise ValueError("Ambiguous inheritance")
    return base.id


def _handler_reused(trees: dict[str, ast.Module], method: str) -> bool:
    # A subclass call to an inherited self.method or super().method may
    # have no resolved inbound edge in the declaring file.
    return any(
        (isinstance(n, ast.Attribute) and n.attr == method
         and not (isinstance(n.value, ast.Name) and n.value.id in ("repo", "service")))
        or (isinstance(n, ast.Constant) and n.value == method)
        for tree in trees.values() for n in ast.walk(tree)
    )


def _single_use(trees: dict[str, ast.Module], layer: str, name: str) -> bool:
    """Graph references are bounded. Reject aliases and additional uses outside the indexed calls."""
    uses = 0
    for tree in trees.values():
        for node in ast.walk(tree):
            if isinstance(node, ast.alias) and (node.name in (name, "*") or (node.name == layer and node.asname)):
                return False
            if isinstance(node, ast.Name) and node.id == name:
                return False
            if isinstance(node, ast.Attribute) and node.attr == name:
                if not isinstance(node.value, ast.Name) or node.value.id not in ("repo", "service"):
                    return False
                uses += node.value.id == layer
            if not isinstance(node, ast.Attribute) and any(
                isinstance(child, ast.Name) and child.id == layer for child in ast.iter_child_nodes(node)
            ):
                return False
    return uses == 1


def _trace(
    index: AppContextIndex, trees: dict[str, ast.Module], path: str, name: str, filtered: bool,
) -> ActionImpact | None:
    graph = index.app_context_graph
    files = index.scan_result.file_map
    directory = path.rsplit("/", 1)[0] + "/"
    manifest = directory.removesuffix("backend/") + "module.yaml"
    document = yaml.safe_load(files[manifest])
    module = document["module"]
    if module["id"] != directory.split("/")[-3]:
        return None
    nodes = {node.node_id: node for node in graph.nodes}
    symbol, = [n for n in graph.nodes if n.node_type == GraphNodeType.SYMBOL
               and n.metadata.get("path") == path and n.metadata.get("qualified_name") == name]
    callee = None
    # Follow the existing resolved symbol graph, never match functions by
    # spelling alone. A helper shared between actions has no unique caller.
    while True:
        source = symbol.metadata["path"]
        method = _definitions(trees[source])[symbol.metadata["qualified_name"]]
        if method.decorator_list:
            return None
        if filtered:
            if any(
                (isinstance(n, ast.Name) and n.id == "search" and not isinstance(n.ctx, ast.Load))
                or (isinstance(n, (ast.ExceptHandler, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == "search")
                or isinstance(n, ast.Match)
                or (isinstance(n, ast.alias) and (n.asname or n.name) == "search")
                for n in ast.walk(method)
            ):
                return None
            if callee is not None and not _forwards_search(method, callee):
                return None
        callers = [e for e in graph.edges if e.target_node_id == symbol.node_id
                   and e.edge_type in (GraphEdgeType.CALLS, GraphEdgeType.REFERENCES)]
        if source in (directory + "handler.py", directory + "base_handler.py"):
            if callers or _handler_reused(trees, method.name):
                return None
            break
        edge, = callers
        layer = "repo" if source == directory + "repo.py" else "service"
        if (edge.metadata.get("reference_target") != f"{layer}.{method.name}"
                or not _single_use(trees, layer, method.name)):
            return None
        symbol = nodes[edge.source_node_id]
        allowed = ("service.py",) if source == directory + "repo.py" else ("handler.py", "base_handler.py")
        if (edge.edge_type != GraphEdgeType.CALLS or edge.metadata.get("resolved") is not True
                or symbol.node_type != GraphNodeType.SYMBOL
                or symbol.metadata.get("path") not in {directory + file for file in allowed}):
            return None
        callee = method

    inherited = source == directory + "base_handler.py"
    owner = _handler_class(trees[directory + "handler.py"], module["handler"], inherited, method.name)
    if symbol.metadata["qualified_name"] != f"{owner}.{method.name}":
        return None
    action, = [a for a in document["actions"] if a.get("handler_method") == method.name]
    action_id = action["id"]
    if sum(a["id"] == action_id for a in document["actions"]) != 1:
        return None
    file_id = context_graph_file_node_id(path)
    module_node, = [nodes[e.source_node_id] for e in graph.edges if e.edge_type == GraphEdgeType.CONTAINS
                    and e.target_node_id == file_id and nodes[e.source_node_id].node_type == GraphNodeType.MODULE]
    endpoint, = [nodes[e.target_node_id] for e in graph.edges if e.edge_type == GraphEdgeType.DECLARES
                 and e.source_node_id == module_node.node_id and nodes[e.target_node_id].metadata.get("action_id") == action_id]
    if (endpoint.node_type != GraphNodeType.API_ENDPOINT or endpoint.metadata.get("source_path") != manifest
            or endpoint.metadata.get("module_id") != module["id"]
            or any(e.target_node_id == endpoint.node_id and e.edge_type == GraphEdgeType.TRIGGERS for e in graph.edges)):
        return None
    return ActionImpact(f"/api/modules/{module['id']}/{action_id}", endpoint.node_id, filtered)


def action_impact(baseline: AppContextIndex, candidate: AppContextIndex, path: str) -> ActionImpact | None:
    """Only one unambiguous, stable action can replace the broad module match."""
    if not re.fullmatch(r"(?:app/)?modules/[A-Za-z0-9_-]+/backend/(?:base_handler|handler|service|repo)\.py", path):
        return None
    try:
        directory = path.rsplit("/", 1)[0] + "/"
        files = baseline.scan_result.file_map
        paths = [p for p in files if p.startswith(directory) and p.endswith(".py")]
        if len(paths) > 16:
            return None
        trees = {p: ast.parse(files[p]) for p in paths}
        after = ast.parse(candidate.scan_result.file_map[path])
        edit = _body_edit(trees[path], after)
        if edit:
            name, filtered = edit
            filtered = filtered and path.endswith("/repo.py")
            first = _trace(baseline, trees, path, name, filtered)
            if first and first == _trace(candidate, {**trees, path: after}, path, name, filtered):
                return first
    except (ValueError, TypeError, KeyError, AttributeError, SyntaxError, RecursionError, yaml.YAMLError):
        # Missing or ambiguous symbols, invalid source and unsupported manifests.
        return None
    return None
