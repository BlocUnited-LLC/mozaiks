"""Normalize model-authored backend code around the code-rendered module layers.

Code renders a persistent module's canonical repository functions and, when an
action declares one, its canonical write event. What a model wrote beside them
is reconciled here instead of reaching runtime:

- a model-authored top-level function or class in ``backend/repo.py`` that
  neither business logic nor any import-time statement reaches (a leftover
  repository class, a duplicate CRUD helper) is removed and the removal is
  logged; decorated definitions, registrations and dynamic imports keep code; a referenced repository class, or referenced code
  calling a Motor-only method, is rejected with the site and the replacement;
- a ``ctx.emit`` literal naming a declared event under another spelling is
  rewritten to the declared type, and a write hook emitting the event its
  canonical write already emits is dropped.

Model-authored Python that ships as written and does not compile is rejected
with its path and line before any of this runs (``invalid_python_diagnostics``).
These cleanups are optional: one whose own result would not parse keeps the
model's file unchanged and logs a warning. Required renderings parse their
result through ``parse_rendered_python``, which names the path, line and
rendered snippet.
"""
from __future__ import annotations

import ast
import io
import keyword
import logging
import re
import warnings
from collections.abc import Mapping
from collections.abc import Set as AbstractSet

from mozaiksai.core.runtime.app.module_loader import CANONICAL_EVENT_PREFIXES
from mozaiksai.core.runtime.persistence.collection_writes import EXPECTED_UPDATED_AT

from .module_action_inventory import canonical_write_event_for

logger = logging.getLogger(__name__)

# Motor cursor/collection API that the runtime PersistenceCollection does not provide.
MOTOR_ONLY_METHODS = frozenset({
    "find", "count_documents", "find_one_and_update", "find_one_and_delete", "estimated_document_count", "to_list",
})
PERSISTENCE_COLLECTION_METHODS = (
    "find_one, find_many (returns a list), count, aggregate, insert_one, update_one, delete_one or delete_many"
)
_HOOK = re.compile(r"^(before|after)_(create|update|delete)_([A-Za-z0-9_]+)$")
_SNIPPET_CONTEXT_LINES = 3
_QUOTED_LINE_LIMIT = 200


class RenderedPythonError(RuntimeError):
    """Code rendering produced Python that does not parse: a builder defect, never model work."""


_Function = ast.FunctionDef | ast.AsyncFunctionDef


def service_entrypoints(tree: ast.Module) -> dict[str, _Function]:
    """Handlers can delegate to module functions or to service methods."""
    entries = {node.name: node for node in tree.body if isinstance(node, _Function)}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for method in node.body:
                if isinstance(method, _Function):
                    entries.setdefault(method.name, method)
    return entries


def _request_aliases(method: _Function, names: set[str]) -> set[str]:
    """Only direct assignments preserve the complete mapping. Selecting a field does not."""
    for statement in method.body:
        if isinstance(statement, (ast.Assign, ast.AnnAssign)):
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            if isinstance(statement.value, ast.Name) and statement.value.id in names:
                names.update(node.id for node in targets if isinstance(node, ast.Name))
    return names


def _delegated_request_names(method: _Function, handler: _Function) -> set[str] | None:
    """Bind whole-request arguments to a service signature at the handler's call site."""
    forwarded = _request_aliases(handler, {handler.args.kwarg.arg} if handler.args.kwarg else set())
    positional = [arg.arg for arg in (*method.args.posonlyargs, *method.args.args)]
    if positional and positional[0] in {"self", "cls"}:
        positional = positional[1:]
    names: set[str] | None = None
    for call in ast.walk(handler):
        if not isinstance(call, ast.Call):
            continue
        target = call.func
        if not ((isinstance(target, ast.Name) and target.id == method.name)
                or (isinstance(target, ast.Attribute) and target.attr == method.name)):
            continue
        if names is None:
            names = set()
        for name, value in zip(positional, call.args, strict=False):
            if isinstance(value, ast.Name) and value.id in forwarded:
                names.add(name)
        for keyword_arg in call.keywords:
            if isinstance(keyword_arg.value, ast.Name) and keyword_arg.value.id in forwarded:
                if keyword_arg.arg:
                    names.add(keyword_arg.arg)
                elif method.args.kwarg:
                    names.add(method.args.kwarg.arg)
    return names


def action_input_keys(method: _Function, fields: set[str], *, handler: _Function | None = None) -> set[str]:
    """Read only action mappings. A declared object field can have its own nested keys."""
    delegated = _delegated_request_names(method, handler) if handler is not None else None
    names: set[str] = set()
    if delegated is not None:
        names = delegated
    else:
        positional = [arg.arg for arg in (*method.args.posonlyargs, *method.args.args)]
        if positional and positional[0] in {"self", "cls"}:
            positional = positional[1:]
        if len(positional) == 2 and positional[0] in {"ctx", "context"} and positional[1] not in fields:
            names.add(positional[1])
        if method.args.kwarg:
            names.add(method.args.kwarg.arg)
    names = _request_aliases(method, names)
    keys: set[str] = set()
    for node in ast.walk(method):
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            obj, key = node.value, node.slice
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr in {"get", "pop"} and node.args):
            obj, key = node.func.value, node.args[0]
        else:
            continue
        if isinstance(obj, ast.Name) and obj.id in names and isinstance(key, ast.Constant) and isinstance(key.value, str):
            keys.add(key.value)
    return keys


def reads_record_precondition(method: _Function, keys: set[str]) -> bool:
    args = method.args
    return any(arg.arg == EXPECTED_UPDATED_AT for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)) or (
        EXPECTED_UPDATED_AT in keys
    )


RECORD_PRECONDITION_HINT = (
    f"Runtime consumes {EXPECTED_UPDATED_AT} before dispatch. Keep it in the request schema and UI. "
    "Remove it from backend arguments and params reads. Keep domain predicates in the scoped write. "
    "Persistence checks the reviewed version and advances updated_at on update_one."
)


def canonical_handler_class(module_id: str, entrypoint: object) -> str:
    """Use the same entrypoint contract at manifest admission and Python rendering."""
    match = re.fullmatch(r"backend\.handler:([A-Za-z_][A-Za-z0-9_]*)", str(entrypoint))
    if not match or keyword.iskeyword(match[1]) or match[1] == "__debug__":
        raise ValueError(
            f"modules/{module_id}/module.yaml: set module.handler=backend.handler:ClassName "
            "using a single valid Python class name"
        )
    return match[1]


def base_handler_class(handler_class: str) -> str:
    for suffix in ("Module", "Handler"):
        stem = handler_class[: -len(suffix)]
        if handler_class.endswith(suffix) and stem:
            return f"{stem}Base{suffix}"
    return f"{handler_class}Base"


def source_lines(source: str) -> list[str]:
    """Split ``source`` at the line breaks ``ast`` counts, keeping them.

    ``str.splitlines`` also breaks at form feeds, vertical tabs, ``\\x1c``-``\\x1e``,
    ``\\x85``, ``\\u2028`` and ``\\u2029``, which Python source treats as ordinary
    characters. Indexing that list by an AST line number edits the wrong line.
    """
    return io.StringIO(source, newline="").readlines()


def syntax_error_diagnostic(path: str, source: str, exc: SyntaxError | ValueError) -> str:
    """``<path>:<line>: <msg>`` followed by the offending source line, quoted up to 200 characters."""
    if not isinstance(exc, SyntaxError) or exc.lineno is None:
        return f"{path}: {exc}"
    lines = source_lines(source)
    line = lines[exc.lineno - 1] if 0 < exc.lineno <= len(lines) else (exc.text or "")
    offending = line.strip()
    if len(offending) > _QUOTED_LINE_LIMIT:
        offending = offending[:_QUOTED_LINE_LIMIT] + " ..."
    message = f"{path}:{exc.lineno}: {exc.msg}"
    if (
        exc.msg == "unexpected character after line continuation character"
        and exc.offset is not None
        and exc.offset >= 2
        and line[exc.offset - 2:exc.offset] == r"\n"
    ):
        message += (
            "; escaped source newline at a Python statement boundary. "
            "Return multiline Python in content and serialize it as JSON once. "
            "Preserve escapes inside Python string literals."
        )
    return f"{message}\n    {offending}" if offending else message


def invalid_python_diagnostics(files: Mapping[str, str]) -> list[str]:
    """One diagnostic per ``.py`` file that does not compile.

    Compiling, not only parsing, also catches what the compiler rejects after
    parsing: ``return`` or ``await`` outside a function, a late
    ``from __future__`` import. Nothing is executed.
    """
    errors: list[str] = []
    for path, source in sorted(files.items()):
        if not path.endswith(".py"):
            continue
        try:
            with warnings.catch_warnings():
                # An invalid escape sequence warns at compile time; the file still compiles.
                warnings.simplefilter("ignore")
                compile(source, path, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as exc:  # ValueError: a null byte on Python 3.11
            errors.append(syntax_error_diagnostic(path, source, exc))
        except (RecursionError, MemoryError) as exc:
            errors.append(f"{path}: source is too deeply nested to compile ({type(exc).__name__}); simplify it")
    return errors


def parse_rendered_python(path: str, source: str) -> ast.Module:
    """Parse code-rendered Python; a failure names the path, line and rendered snippet."""
    try:
        return ast.parse(source, filename=path)
    except (SyntaxError, ValueError) as exc:
        lineno = getattr(exc, "lineno", None) or 1
        lines = source_lines(source)
        start = max(1, lineno - _SNIPPET_CONTEXT_LINES)
        snippet = "".join(
            f"{number:>5} | {lines[number - 1].rstrip()}\n"
            for number in range(start, min(len(lines), lineno + _SNIPPET_CONTEXT_LINES) + 1)
        )
        raise RenderedPythonError(
            f"code rendering produced Python that does not parse: "
            f"{syntax_error_diagnostic(path, source, exc).splitlines()[0]}\n{snippet}".rstrip()
        ) from exc


def _top_level_functions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef]:
    return {
        node.name: node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and not (node.name.startswith("__") and node.name.endswith("__"))
    }


def _import_time_roots(tree: ast.Module) -> set[str]:
    """Names live at import: used by any top-level statement other than an undecorated definition.

    Assignments, subscript registrations (``HANDLERS["x"] = f``), module-level
    ``if`` blocks and decorated definitions all run when the module is imported,
    so everything they touch is used even when no business logic names it.
    """
    roots: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.decorator_list:
                continue
            roots.add(node.name)
        roots |= _names(node)
    return roots


def _imports_dynamically(tree: ast.AST) -> bool:
    """True when code can reach a module by computed name (importlib, __import__, sys.modules)."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in {"__import__", "import_module"}:
            return True
        if isinstance(node, ast.Attribute) and (
            node.attr == "import_module"
            or (node.attr == "modules" and isinstance(node.value, ast.Name) and node.value.id == "sys")
        ):
            return True
        if isinstance(node, ast.ImportFrom) and (
            node.module == "importlib" or (node.module == "sys" and any(a.name == "modules" for a in node.names))
        ):
            return True
        if isinstance(node, ast.Import) and any(alias.name.split(".")[0] == "importlib" for alias in node.names):
            return True
    return False


def _names(node: ast.AST) -> set[str]:
    return {item.id for item in ast.walk(node) if isinstance(item, ast.Name)}


def repository_references(sources: Mapping[str, str]) -> tuple[dict[str, str], bool]:
    """Map each ``backend/repo.py`` name the given sources use to its first use site.

    The flag is False when a source uses the repository opaquely (a star import,
    the module object passed around or reflected on, a dynamic import through
    importlib, ``__import__`` or ``sys.modules``, or unparseable source), so no
    definition can be proven unused.
    """
    sites: dict[str, str] = {}
    for path, source in sources.items():
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return sites, False
        if _imports_dynamically(tree):
            return sites, False
        aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                imports_repo_names = (node.level == 1 and module == "repo") or module.endswith(".backend.repo")
                imports_repo_module = (node.level == 1 and not module) or module.endswith(".backend")
                for alias in node.names:
                    if imports_repo_names:
                        if alias.name == "*":
                            return sites, False
                        sites.setdefault(alias.name, f"{path}:{node.lineno}")
                    elif imports_repo_module and alias.name == "repo":
                        aliases.add(alias.asname or "repo")
            elif isinstance(node, ast.Import) and any(alias.name.endswith(".backend.repo") for alias in node.names):
                return sites, False
        if not aliases:
            continue
        bases = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in aliases:
                sites.setdefault(node.attr, f"{path}:{node.lineno}")
            elif isinstance(node, ast.Name) and node.id in aliases and id(node) not in bases:
                return sites, False
    return sites, True


def _same_stored_datetime(
    test: ast.expr, reads: dict[str, dict[str, str]], stamps: set[str],
) -> ast.Compare | None:
    for check in ast.walk(test):
        if not isinstance(check, ast.Compare) or len(check.ops) != 1 or not isinstance(check.ops[0], (ast.Eq, ast.NotEq)):
            continue
        left, right = check.left, check.comparators[0]
        ref, stamp = (right, left) if isinstance(left, ast.Name) else (left, right)
        if not isinstance(stamp, ast.Name) or stamp.id not in stamps:
            continue
        if isinstance(ref, ast.Subscript):
            row, key = ref.value, ref.slice
        elif isinstance(ref, ast.Call) and isinstance(ref.func, ast.Attribute) and ref.func.attr == "get" and ref.args:
            row, key = ref.func.value, ref.args[0]
        else:
            continue
        if isinstance(row, ast.Name) and isinstance(key, ast.Constant) and isinstance(key.value, str):
            if reads.get(row.id, {}).get(key.value) == stamp.id:
                return check
    return None


def _raw_clock(value: ast.expr) -> bool:
    return (
        isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
        and value.func.attr in {"now", "utcnow"} and ast.unparse(value.func.value).split(".")[-1] == "datetime"
    )


def _unsafe_datetime_readback(function: ast.AsyncFunctionDef, clock_args: set[str]) -> ast.Compare | None:
    """Follow a simple $set, find_one and exact comparison of the newly written datetime.

    Keep prior-version filters, unrelated reads and explicitly normalized values out of this check.
    """
    stamps = {
        arg.arg for arg in (*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs)
        if arg.arg in clock_args and arg.annotation and ast.unparse(arg.annotation).split(".")[-1] == "datetime"
    }
    documents: dict[str, dict[str, ast.expr]] = {}
    written: dict[str, dict[str, str]] = {}
    filters: dict[str, dict[str, str]] = {}
    reads: dict[str, dict[str, str]] = {}

    def fields(expr: ast.expr | None) -> dict[str, ast.expr]:
        if isinstance(expr, ast.Name):
            return documents.get(expr.id, {})
        if isinstance(expr, ast.Dict):
            return {k.value: v for k, v in zip(expr.keys, expr.values, strict=True)
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)}
        return {}

    for stmt in function.body:
        if isinstance(stmt, (ast.If, ast.Return)):
            test = stmt.test if isinstance(stmt, ast.If) else stmt.value
            if test and reads and (match := _same_stored_datetime(test, reads, stamps)):
                return match
            continue
        target = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
        elif isinstance(stmt, ast.AnnAssign):
            target = stmt.target
        if not isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.Expr)) or stmt.value is None:
            continue
        value = stmt.value
        if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
            if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                documents.setdefault(target.value.id, {})[target.slice.value] = value
        if isinstance(target, ast.Name):
            reads.pop(target.id, None)
            documents[target.id] = dict(fields(value))
            stamps.discard(target.id)
            if _raw_clock(value):
                stamps.add(target.id)
            written.pop(target.id, None)
        if not isinstance(value, ast.Await) or not isinstance(value.value, ast.Call):
            continue
        call = value.value
        if not isinstance(call.func, ast.Attribute) or not isinstance(call.func.value, ast.Name):
            continue
        handle = call.func.value.id
        if call.func.attr not in {"update_one", "find_one"}:
            continue
        query_arg = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "query"), None)
        query = {k: ast.dump(v) for k, v in fields(query_arg).items()}
        if call.func.attr == "update_one":
            filters[handle] = query
            update = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == "update"), None)
            written[handle] = {k: v.id for k, v in fields(fields(update).get("$set")).items()
                               if isinstance(v, ast.Name) and v.id in stamps}
        elif isinstance(target, ast.Name) and handle in written and query and query.items() <= filters[handle].items():
            reads[target.id] = written[handle]
    return None


def _ends_in_raise(statements: list[ast.stmt]) -> bool:
    """Prove failure only for a final raise or branches that both raise, with no earlier success."""
    if not statements:
        return False
    last = statements[-1]
    if any(isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom)) for stmt in statements for node in ast.walk(stmt)):
        return False
    return isinstance(last, ast.Raise) or (
        isinstance(last, ast.If) and _ends_in_raise(last.body) and _ends_in_raise(last.orelse)
    )


def _backend_calls(
    source: str, target: str, actions: set[str] | None = None, *, seen_methods: set[str] | None = None,
) -> tuple[dict[str, int], dict[str, set[str]]]:
    """Find mandatory sibling calls and the keyword arguments passed raw clock values.

    Do not infer mandatory calls from nested expressions, rejection branches, exception
    handlers or a path after a possible successful return.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}, {}
    calls: dict[str, int] = {}
    clocks: dict[str, set[str]] = {}
    if actions is None:
        handlers = [cls for cls in tree.body if isinstance(cls, ast.ClassDef)]
        if len(handlers) != 1:  # Do not guess which class provides the declared methods.
            return calls, clocks
        methods = [node for node in handlers[0].body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        functions: list[ast.stmt] = [
            method for method in methods
            if not method.name.startswith("_") and (not seen_methods or method.name not in seen_methods)
        ]
        if seen_methods is not None:
            seen_methods.update(method.name for method in methods)
    else:
        functions = tree.body
    for fn in functions:
        if not isinstance(fn, ast.AsyncFunctionDef) or fn.decorator_list:
            continue
        # Accept direct sibling imports, including aliases. Skip rebound names.
        bindings: dict[str, str] = {}
        for stmt in (*tree.body, *fn.body):
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                for item in stmt.names:
                    alias = item.asname or item.name
                    bindings.pop(alias, None)
                    if isinstance(stmt, ast.ImportFrom) and stmt.level == 1:
                        if not stmt.module and item.name == target:
                            bindings[alias] = ""
                        elif stmt.module == target:
                            bindings[alias] = item.name
        for node in ast.walk(fn):
            if isinstance(node, ast.arg):
                bindings.pop(node.arg, None)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                bindings.pop(node.id, None)
        mandatory = actions is None or fn.name in actions
        raw: set[str] = set()
        for stmt in fn.body:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value:
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                for bound in targets:
                    if isinstance(bound, ast.Name):
                        if _raw_clock(stmt.value):
                            raw.add(bound.id)
                        else:
                            raw.discard(bound.id)
            if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.Expr, ast.Return)):
                value = stmt.value
                if isinstance(value, ast.Await) and isinstance(value.value, ast.Call):
                    func = value.value.func
                    name = ""
                    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and bindings.get(func.value.id) == "":
                        name = func.attr
                    elif isinstance(func, ast.Name) and bindings.get(func.id):
                        name = bindings[func.id]
                    if name:
                        if mandatory:
                            calls.setdefault(name, value.lineno)
                        for kw in value.value.keywords:
                            if kw.arg and (_raw_clock(kw.value) or isinstance(kw.value, ast.Name) and kw.value.id in raw):
                                clocks.setdefault(name, set()).add(kw.arg)
            if isinstance(stmt, ast.Raise) or any(isinstance(n, ast.Return) for n in ast.walk(stmt)):
                mandatory = False
    return calls, clocks


def _repository_calls(
    path: str, sources: Mapping[str, str], failures: dict[str, int],
) -> tuple[list[str], dict[str, set[str]]]:
    backend = path.removesuffix("repo.py")
    actions: set[str] = set()
    if failures:
        seen_methods: set[str] = set()
        for file in ("handler.py", "base_handler.py"):
            # A hand-written override takes precedence over its inherited dispatch.
            dispatch, _ = _backend_calls(sources.get(backend + file, ""), "service", seen_methods=seen_methods)
            actions.update(dispatch)
    service = backend + "service.py"
    calls, clocks = _backend_calls(sources.get(service, ""), "repo", actions)
    return [
        f"{path}:{failures[name]}: {name} always raises on a required call from {service}:{calls[name]}. "
        "Implement a success path using ctx.persistence.collection. Preserve validation, scope and concurrency "
        "conditions with a supported conditional write. If the reviewed design requires an unavailable guarantee, "
        "report the design gap instead of shipping a failing action."
        for name in sorted(failures.keys() & calls.keys())
    ], clocks


def prune_repository(
    path: str, source: str, *, module_id: str, code_owned: set[str], business_sources: Mapping[str, str],
    prune_unused: bool = True,
) -> str:
    """Remove model-authored repo definitions no business logic references.

    ``code_owned`` names the functions code rendered into ``source``;
    ``business_sources`` are the module's other backend files. A referenced
    model-authored class, or referenced model code calling a Motor-only method,
    is rejected with every site in one message.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source  # The module implementation gate reports syntax errors.
    sites, provable = repository_references(business_sources)
    provable = provable and not _imports_dynamically(tree)
    functions = _top_level_functions(tree)
    rendered = sorted(name for name in code_owned if name in functions and not name.startswith("_"))
    rendered_clause = f"; code renders {', '.join(rendered)}" if rendered else ""
    errors: list[str] = []
    for name, site in sorted(sites.items()):
        node = functions.get(name)
        if isinstance(node, ast.ClassDef) and name not in code_owned:
            errors.append(
                f"{site}: uses repo.{name}, a model-authored repository class ({path}:{node.lineno}). The "
                f"repository of persistent module {module_id!r} is module-level functions{rendered_clause}. "
                f"Write the persistence this class performs as module-level repo functions taking ctx, over "
                f"ctx.persistence.collection({module_id!r}, <collection>), and call them as repo.<function>(ctx, ...)."
            )

    def closure(start: set[str]) -> set[str]:
        reached: set[str] = set()
        pending = [name for name in start if name in functions]
        while pending:
            name = pending.pop()
            if name in reached:
                continue
            reached.add(name)
            pending.extend(used for used in _names(functions[name]) if used in functions and used not in reached)
        return reached

    referenced = closure({*code_owned, *sites})
    live = closure({*code_owned, *sites, *_import_time_roots(tree)})
    failures = {
        name: fn.body[-1].lineno for name in sites.keys() - code_owned
        if isinstance(fn := functions.get(name), ast.AsyncFunctionDef)
        and not fn.decorator_list and _ends_in_raise(fn.body)
    }
    clock_args: dict[str, set[str]] = {}
    if failures or ("update_one" in source and "find_one" in source and "datetime" in source):
        call_errors, clock_args = _repository_calls(path, business_sources, failures)
        errors.extend(call_errors)
    # Only code a business use site reaches is held to the persistence API here.
    for name in sorted(referenced - code_owned):
        function = functions[name]
        if isinstance(function, ast.AsyncFunctionDef) and (
            check := _unsafe_datetime_readback(function, clock_args.get(name, set()))
        ):
            errors.append(
                f"{path}:{check.lineno}: {name} compares a reread field to a newly written datetime. "
                "BSON stores milliseconds, so this can reject a successful write. Keep the expected version "
                "and other conditions in update_one's query. For a conditional update check result.matched_count "
                "and return the stored record. For timestamp versions use next_record_timestamp on the stored "
                "version (from mozaiksai.core.runtime.persistence) before writing."
            )
        for call in ast.walk(functions[name]):
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in MOTOR_ONLY_METHODS:
                used_by = sites.get(name, "a referenced repo definition")
                errors.append(
                    f"{path}:{call.lineno}: {name} (used by {used_by}) calls {call.func.attr}, which is not a "
                    f"PersistenceCollection method; use {PERSISTENCE_COLLECTION_METHODS}."
                )
    if errors:
        raise ValueError("\n".join(dict.fromkeys(errors)))
    if not prune_unused:
        return source
    # An opaque use proves nothing dead. Otherwise only an undecorated top-level
    # function or class that nothing live reaches is removed.
    removed = [] if not provable else sorted(
        name for name, node in functions.items() if name not in live and not node.decorator_list
    )
    if not removed:
        return source
    lines = source_lines(source)
    spans = [(functions[name].lineno - 1, functions[name].end_lineno or functions[name].lineno) for name in removed]
    for start, end in sorted(spans, reverse=True):
        del lines[start:end]
    try:
        pruned = _drop_unused_imports("".join(lines))
        pruned = re.sub(r"\n{4,}", "\n\n\n", pruned).lstrip("\n")
        ast.parse(pruned, filename=path)
    except SyntaxError as exc:
        # Pruning is a cleanup; it must never turn a parseable model file into one that is not.
        logger.warning(
            "REPO_PRUNE_SKIPPED: %s: removing %s would leave Python that does not parse (line %s: %s); "
            "the model-authored file is kept unchanged",
            path, removed, exc.lineno, exc.msg,
        )
        return source
    logger.warning(
        "REPO_CODE_DISCARDED: %s: removed model-authored definitions %s that no business logic references; "
        "the canonical repository of %s is code-rendered",
        path, removed, module_id,
    )
    return pruned


def _drop_unused_imports(source: str) -> str:
    tree = ast.parse(source)
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    used.update(
        node.value.id for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
    )
    lines = source_lines(source)
    for node in reversed(tree.body):
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            bound = [
                (alias.asname or alias.name.split(".")[0]) for alias in node.names
            ]
            if bound and all(name not in used and name != "*" for name in bound):
                del lines[node.lineno - 1:node.end_lineno or node.lineno]
    return "".join(lines)


def reconcile_emit_literals(
    path: str, source: str, *, declared: set[str], aliases: Mapping[str, str], write_events: Mapping[str, str],
    canonical_events: AbstractSet[str] = frozenset(),
) -> str:
    """Point ``ctx.emit`` literals at declared event types.

    ``write_events`` maps each canonical write action id to the event it emits;
    a hook of that write emitting the same event would publish it twice, so the
    hook's emit statement is removed. ``canonical_events`` are all canonical
    write events of the module: emitting one the module does not declare is
    rejected, because whether that event exists is the design's decision.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    lines = source_lines(source)
    renames: list[tuple[int, int, int, str]] = []
    removals: list[tuple[int, int, str]] = []
    notes: list[str] = []
    errors: list[str] = []
    for function in tree.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        hook = _HOOK.match(function.name) if not isinstance(function, ast.ClassDef) else None
        hook_event = write_events.get(f"{hook[2]}_{hook[3]}") if hook else None
        statements = {
            id(node.value.value): node for node in ast.walk(function)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Await)
        }
        for call in ast.walk(function):
            if not (
                isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "emit"
                and call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)
            ):
                continue
            literal = call.args[0].value
            target = literal
            if literal not in declared:
                canonical = canonical_write_event_for(literal, aliases)
                prefixed = f"domain.{literal}"
                if canonical in declared:
                    target = canonical
                elif not literal.startswith(CANONICAL_EVENT_PREFIXES) and prefixed in declared:
                    target = prefixed
                elif canonical in canonical_events:
                    errors.append(
                        f"{path}:{call.lineno}: {function.name} emits {literal!r}, which names the canonical write "
                        f"event {canonical!r}; the module contract does not declare it. Code emits a canonical write "
                        "event itself when the approved design or module contract names it; remove this emit."
                    )
                    continue
            if hook_event is not None and target == hook_event:
                statement = statements.get(id(call))
                if statement is None:
                    errors.append(
                        f"{path}:{call.lineno}: {function.name} emits {literal!r}, which its canonical write already "
                        f"emits as {hook_event!r} after this hook returns; remove the emit from the hook."
                    )
                    continue
                removals.append((statement.lineno, statement.end_lineno or statement.lineno, " " * statement.col_offset))
                notes.append(f"{function.name} no longer emits {literal!r}; its canonical write emits {hook_event!r}")
                continue
            if target != literal:
                node = call.args[0]
                if node.lineno != node.end_lineno:
                    continue
                renames.append((node.lineno, node.col_offset, node.end_col_offset or node.col_offset, target))
                notes.append(f"{function.name} emits {literal!r} -> {target!r}")
    if errors:
        raise ValueError("\n".join(errors))
    if not renames and not removals:
        return source
    for lineno, start, end, target in sorted(renames, reverse=True):
        line = lines[lineno - 1]
        encoded = line.encode("utf-8")
        lines[lineno - 1] = (encoded[:start] + repr(target).encode("utf-8") + encoded[end:]).decode("utf-8")
    for start, end, indent in sorted(removals, reverse=True):
        lines[start - 1:end] = []
        # A hook left without statements still returns: None leaves the payload unchanged.
        try:
            ast.parse("".join(lines))
        except SyntaxError:
            lines.insert(start - 1, f"{indent}return None\n")
    rendered = "".join(lines)
    try:
        ast.parse(rendered, filename=path)
    except SyntaxError as exc:
        # Normalization is a cleanup; it must never turn a parseable model file into one that is not.
        logger.warning(
            "EMIT_LITERAL_NORMALIZATION_SKIPPED: %s: %s would leave Python that does not parse (line %s: %s); "
            "the model-authored file is kept unchanged",
            path, "; ".join(notes), exc.lineno, exc.msg,
        )
        return source
    for note in notes:
        logger.info("EMIT_LITERAL_NORMALIZED: %s: %s", path, note)
    return rendered


__all__ = [
    "MOTOR_ONLY_METHODS",
    "PERSISTENCE_COLLECTION_METHODS",
    "RenderedPythonError",
    "invalid_python_diagnostics",
    "parse_rendered_python",
    "prune_repository",
    "reconcile_emit_literals",
    "repository_references",
    "source_lines",
    "syntax_error_diagnostic",
]
