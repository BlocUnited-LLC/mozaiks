"""Keep workflow module identities stable across a workflow tool reload in tests."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager

WORKFLOW_NAMESPACES = ("workflows", "factory_app.workflows")


def _owned(name: str) -> bool:
    return any(name == prefix or name.startswith(prefix + ".") for prefix in WORKFLOW_NAMESPACES)


@contextmanager
def preserved_workflow_modules() -> Iterator[None]:
    """Restore workflow module objects after code that reloads a workflow's tools.

    Loading a workflow's tools drops that workflow's modules and the shared
    ``_shared`` helpers from ``sys.modules``, so helper edits take effect
    without a restart. Tool modules of other workflows keep their references to
    the old helpers. A later test that imports a helper afresh and patches it
    would then patch a copy the code under test never calls.
    """
    saved = {name: module for name, module in sys.modules.items() if _owned(name)}
    try:
        yield
    finally:
        for name in [name for name in sys.modules if _owned(name)]:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
        for name, module in saved.items():
            parent, _, child = name.rpartition(".")
            if parent in sys.modules:
                setattr(sys.modules[parent], child, module)
