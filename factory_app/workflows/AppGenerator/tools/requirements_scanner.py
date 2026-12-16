"""
requirements_scanner — render a generated app's requirements.txt.

Called by generate_and_download.py after the full files_map is assembled.
Third-party packages come from the generated Python imports (stdlib ast only).
The Mozaiks runtime line is code-owned: the caller passes the exact runtime
requirement (or the refusal when the runtime revision was refused), and any
runtime line an agent or a compilation plan wrote is replaced by it, keeping
the extras that line asked for.
"""

from __future__ import annotations

import ast
import sys

from mozaiksai.source_revision import (
    UNPINNED_RUNTIME_PREFIX,
    RuntimeRevisionRefused,
    is_runtime_package_requirement_line,
    is_runtime_requirement_line,
    runtime_requirement_extras,
    unpinned_runtime_comment,
)

# sys.stdlib_module_names is Python 3.10+; fall back to a curated set.
try:
    _STDLIB: frozenset[str] = frozenset(sys.stdlib_module_names)  # type: ignore[attr-defined]
except AttributeError:
    _STDLIB: frozenset[str] = frozenset({  # type: ignore[no-redef]
        "__future__", "abc", "ast", "asyncio", "base64", "builtins", "collections",
        "contextlib", "copy", "dataclasses", "datetime", "enum", "functools", "hashlib",
        "hmac", "http", "importlib", "inspect", "io", "itertools", "json", "logging",
        "math", "os", "pathlib", "pickle", "platform", "queue", "random", "re",
        "shutil", "signal", "socket", "sqlite3", "string", "struct", "subprocess",
        "sys", "tempfile", "threading", "time", "traceback", "types", "typing",
        "unittest", "urllib", "uuid", "warnings", "weakref", "zipfile",
    })

# Packages installed by the mozaiks framework itself — no need to re-declare,
# and never a package index name (a requirement of that name could replace
# Mozaiks files).
_FRAMEWORK_ROOTS: frozenset[str] = frozenset({
    "mozaiksai", "mozaiks_cli", "factory_app", "mozaiks_chat_ui", "web_shell", "logs", "ag2", "workflows",
})

# Import name → PyPI package name when they differ.
_IMPORT_TO_PYPI: dict[str, str] = {
    "PIL":          "Pillow",
    "bs4":          "beautifulsoup4",
    "sklearn":      "scikit-learn",
    "cv2":          "opencv-python",
    "yaml":         "PyYAML",
    "dotenv":       "python-dotenv",
    "jose":         "python-jose",
    "dateutil":     "python-dateutil",
    "attr":         "attrs",
    "pkg_resources": "setuptools",
    "boto3":        "boto3",
    "botocore":     "botocore",
    "pymongo":      "pymongo",
    "bson":         "pymongo",
    "motor":        "motor",
    "pydantic":     "pydantic",
    "fastapi":      "fastapi",
    "httpx":        "httpx",
    "aiohttp":      "aiohttp",
    "requests":     "requests",
    "openai":       "openai",
    "anthropic":    "anthropic",
    "sendgrid":     "sendgrid",
    "twilio":       "twilio",
    "jwt":          "PyJWT",
    "cryptography": "cryptography",
    "celery":       "celery",
    "redis":        "redis",
    "sqlalchemy":   "SQLAlchemy",
    "alembic":      "alembic",
    "elasticsearch": "elasticsearch",
    "google":       "google-cloud-core",
    "azure":        "azure-core",
}


def _extract_top_level_imports(source: str) -> set[str]:
    """Return top-level package names imported by source."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()

    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            # level > 0 means relative import — skip (internal module)
            if node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return names


def scan_requirements(files_map: dict[str, str], *, runtime_requirement: str | None) -> str:
    """
    Scan every .py file in files_map and return requirements.txt content.

    Excludes:
    - stdlib modules
    - framework packages (mozaiksai, ag2, ...)
    - directories and .py modules at the bundle root
    - relative/internal imports
    - names starting with _ (private / test artifacts)

    Applies known import-name → PyPI-name mappings and sorts alphabetically.
    ``runtime_requirement``, the exact Mozaiks runtime line, comes first when given.
    """
    packages: set[str] = set()
    local_roots: set[str] = set()

    for path in files_map:
        if not isinstance(path, str):
            continue
        root, separator, _ = path.replace("\\", "/").partition("/")
        if separator and root:
            local_roots.add(root)
        elif root.endswith(".py"):
            local_roots.add(root.removesuffix(".py"))

    for path, content in files_map.items():
        if not isinstance(path, str) or not path.endswith(".py"):
            continue
        if not content:
            continue

        for raw in _extract_top_level_imports(content):
            if not raw or raw.startswith("_"):
                continue
            if raw in _STDLIB:
                continue
            if (
                raw in local_roots
                or raw in _FRAMEWORK_ROOTS
                or any(raw.startswith(r + ".") for r in _FRAMEWORK_ROOTS)
            ):
                continue
            packages.add(_IMPORT_TO_PYPI.get(raw, raw))

    # The runtime line is owned by the caller, never inferred from an import.
    packages.discard("mozaiks")
    extras = sorted(packages, key=str.lower)
    lines = [*([runtime_requirement] if runtime_requirement else []), *extras]
    return "\n".join(lines) + "\n" if lines else ""


def _with_extras(requirement: str, extras: list[str]) -> str:
    """``requirement`` (``mozaiks @ <archive>``) asking also for ``extras``."""
    name, separator, location = requirement.partition(" @ ")
    merged = sorted(set(runtime_requirement_extras(requirement)) | set(extras))
    if not merged or not separator:
        return requirement
    return f"{name.split('[', 1)[0].strip()}[{','.join(merged)}]{separator}{location}"


def render_requirements(
    files_map: dict[str, str], *, runtime_requirement: str | None,
    unpinned: RuntimeRevisionRefused | None = None,
) -> str:
    """Return the bundle's requirements.txt with exactly the code-owned runtime line.

    An existing requirements.txt (from a compilation plan or an agent) keeps its
    lines except any that install the Mozaiks runtime or name a package that is
    part of Mozaiks itself, such as ``mozaiksai`` (the runtime line installs
    those); otherwise the generated imports are scanned. ``runtime_requirement`` is prepended when given, with
    any extras (such as ``[azure]``) the replaced runtime lines asked for. When
    the runtime was refused, ``unpinned`` is recorded as the first line, a
    comment that names the refusal for anyone who opens the folder.
    """
    existing = files_map.get("requirements.txt")
    if isinstance(existing, str):
        lines = [line for line in existing.splitlines() if not line.strip().startswith(UNPINNED_RUNTIME_PREFIX.strip())]
        extras = sorted({extra for line in lines for extra in runtime_requirement_extras(line)})
        kept = [
            line for line in lines
            if not is_runtime_requirement_line(line) and not is_runtime_package_requirement_line(line)
        ]
        while kept and not kept[-1].strip():
            kept.pop()
        if runtime_requirement:
            runtime_requirement = _with_extras(runtime_requirement, extras)
        rendered = [*([runtime_requirement] if runtime_requirement else []), *kept]
        text = "\n".join(rendered) + "\n" if rendered else ""
    else:
        text = scan_requirements(files_map, runtime_requirement=runtime_requirement)
    if unpinned is not None and not runtime_requirement:
        text = unpinned_runtime_comment(unpinned) + "\n" + text
    return text


__all__ = ["render_requirements", "scan_requirements"]

