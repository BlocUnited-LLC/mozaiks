"""Stage only the exact runtime fixture declarations from the pinned source."""
import ast
from pathlib import Path
import sys


def select(path, names):
    source = path.read_text()
    nodes = {}
    for node in ast.parse(source).body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)):
            nodes[node.name] = node
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            nodes[node.targets[0].id] = node
    return "\n\n".join(ast.get_source_segment(source, nodes[name]) for name in names)


def main(product, target):
    tests = product / "tests"
    target.mkdir()
    (target / "__init__.py").touch()
    declarations = [
        "import json\nfrom typing import Any\nfrom ag2 import Agent\n"
        "from pydantic import BaseModel, ConfigDict\n"
        "from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerRequest",
        select(tests / "test_task_batch_contracts.py", ["_runner_request"]),
        select(tests / "test_task_reply_correction.py", ["_Property", "_Output", "_VALID", "_WRAPPED", "_request"]),
    ]
    (target / "test_task_reply_correction.py").write_text(
        "from __future__ import annotations\n\n" + "\n\n".join(declarations) + "\n"
    )


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
