"""
requirements_scanner.py pure helper unit tests.

Covers:
  _extract_top_level_imports:
    - empty source → empty set
    - syntax error → empty set
    - simple "import foo" → {"foo"}
    - "import foo.bar" → {"foo"} (only top-level)
    - "from foo import bar" → {"foo"}
    - "from foo.bar import baz" → {"foo"}
    - relative imports skipped ("from .foo import bar" → not included)
    - multiple imports → all collected
    - aliased imports ("import foo as f") → {"foo"}
    - duplicate imports → deduplicated (set)
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory_app.workflows.AppGenerator.tools.requirements_scanner import (
    _extract_top_level_imports,
    render_requirements,
    scan_requirements,
)
from mozaiksai.source_revision import (
    RuntimeRevisionRefused,
    recorded_runtime_refusal,
    runtime_requirement,
    unpinned_runtime_comment,
)

RUNTIME = runtime_requirement("c" * 40)


class TestExtractTopLevelImports:
    def test_empty_source_returns_empty_set(self):
        assert _extract_top_level_imports("") == set()

    def test_syntax_error_returns_empty_set(self):
        assert _extract_top_level_imports("def (broken:") == set()

    def test_simple_import(self):
        result = _extract_top_level_imports("import foo")
        assert result == {"foo"}

    def test_dotted_import_top_level_only(self):
        result = _extract_top_level_imports("import foo.bar.baz")
        assert result == {"foo"}

    def test_from_import(self):
        result = _extract_top_level_imports("from foo import bar")
        assert result == {"foo"}

    def test_from_dotted_import_top_level_only(self):
        result = _extract_top_level_imports("from foo.bar import baz")
        assert result == {"foo"}

    def test_relative_import_excluded(self):
        result = _extract_top_level_imports("from .utils import helper")
        assert result == set()

    def test_relative_dotdot_import_excluded(self):
        result = _extract_top_level_imports("from ..core import something")
        assert result == set()

    def test_multiple_imports_all_collected(self):
        source = "import requests\nimport yaml\nfrom fastapi import FastAPI"
        result = _extract_top_level_imports(source)
        assert "requests" in result
        assert "yaml" in result
        assert "fastapi" in result

    def test_aliased_import(self):
        result = _extract_top_level_imports("import numpy as np")
        assert "numpy" in result

    def test_duplicate_imports_deduplicated(self):
        source = "import foo\nimport foo\nfrom foo import bar"
        result = _extract_top_level_imports(source)
        # set — only one entry for "foo"
        assert result == {"foo"}

    def test_multiple_names_in_one_import(self):
        result = _extract_top_level_imports("import os, sys, re")
        assert "os" in result
        assert "sys" in result
        assert "re" in result

    def test_function_not_traversed_as_import(self):
        source = "def foo():\n    import bar\n"
        # ast.walk traverses all nodes, so nested imports ARE caught
        result = _extract_top_level_imports(source)
        assert "bar" in result

    def test_comment_only_returns_empty(self):
        assert _extract_top_level_imports("# no imports here") == set()

    def test_string_only_returns_empty(self):
        assert _extract_top_level_imports('"just a string"') == set()


class TestScanRequirements:
    def test_bson_imports_use_pymongo_distribution(self):
        files = {
            "modules/notes/backend/repo.py": "from bson import ObjectId\nfrom bson.json_util import dumps\n",
            "modules/notes/backend/service.py": "import bson\nimport pymongo\n",
        }

        assert scan_requirements(files, runtime_requirement=RUNTIME) == f"{RUNTIME}\npymongo\n"

    def test_recorded_bundle_lists_only_framework_and_third_party_packages(self):
        fixture = Path(__file__).parent / "fixtures" / "runtime_smoke_good_bundle_fdfa818e.json"
        files = json.loads(fixture.read_text(encoding="utf-8"))["files"]

        assert scan_requirements(files, runtime_requirement=RUNTIME) == f"{RUNTIME}\nhttpx\nPyYAML\n"

    def test_bundle_root_directories_are_not_dependencies(self):
        files = {
            "main.py": (
                "import services.integrations.client\n"
                "import modules.tasks.backend.handler\n"
                "import config.settings\n"
                "import data.contract\n"
                "import ui.pages\n"
                "import httpx\n"
            ),
            "services/integrations/client.py": "",
            "modules/tasks/backend/handler.py": "",
            "config/settings.yaml": "",
            "data/contract.json": "{}",
            "ui/pages/home.yaml": "",
        }

        assert scan_requirements(files, runtime_requirement=RUNTIME) == f"{RUNTIME}\nhttpx\n"

    def test_bundle_root_python_file_is_not_a_dependency(self):
        files = {
            "main.py": "import helpers\nimport requests\n",
            "helpers.py": "def helper():\n    pass\n",
        }

        assert scan_requirements(files, runtime_requirement=RUNTIME) == f"{RUNTIME}\nrequests\n"

    def test_refused_runtime_writes_only_third_party_packages(self):
        files = {"modules/notes/backend/service.py": "import httpx\nimport mozaiks\n"}

        assert scan_requirements(files, runtime_requirement=None) == "httpx\n"
        assert scan_requirements({"app.json": "{}"}, runtime_requirement=None) == ""


class TestRenderRequirements:
    def test_existing_runtime_lines_are_replaced_and_other_lines_kept(self):
        existing = (
            "# runtime support\nmozaiks==0.2.0\nhttpx>=0.27\n"
            "mozaiks @ https://example.invalid/old.zip\nPyYAML\n\n"
        )
        files = {"requirements.txt": existing, "main.py": "import requests\n"}

        assert render_requirements(files, runtime_requirement=RUNTIME) == (
            f"{RUNTIME}\n# runtime support\nhttpx>=0.27\nPyYAML\n"
        )
        assert render_requirements(files, runtime_requirement=None) == "# runtime support\nhttpx>=0.27\nPyYAML\n"

    def test_lines_naming_a_mozaiks_package_are_dropped(self):
        # The runtime line installs these; an agent line naming one would be
        # installed from the package index over Mozaiks files.
        files = {"requirements.txt": "mozaiksai\nhttpx\nmozaiks_cli==1.0\nlogs\nlogs-helper\n"}

        assert render_requirements(files, runtime_requirement=RUNTIME) == f"{RUNTIME}\nhttpx\nlogs-helper\n"

    def test_imports_of_mozaiks_packages_are_not_dependencies(self):
        files = {"modules/notes/backend/service.py": (
            "import mozaiksai.core\nfrom logs.logging_config import get_logger\nimport mozaiks_cli\n"
            "import web_shell\nimport mozaiks_chat_ui\nimport factory_app\nimport httpx\n"
        )}

        assert scan_requirements(files, runtime_requirement=RUNTIME) == f"{RUNTIME}\nhttpx\n"

    def test_missing_requirements_are_scanned(self):
        files = {"main.py": "import requests\n"}

        assert render_requirements(files, runtime_requirement=RUNTIME) == f"{RUNTIME}\nrequests\n"

    def test_extras_of_replaced_runtime_lines_stay_on_the_pin(self):
        # The documented Key Vault edit, or an agent line asking for a provider extra.
        files = {"requirements.txt": "mozaiks[gemini]==0.2.0\nhttpx\nmozaiks[Azure] @ https://example.invalid/x.zip\n"}

        assert render_requirements(files, runtime_requirement=RUNTIME) == (
            f"{runtime_requirement('c' * 40, ['azure', 'gemini'])}\nhttpx\n"
        )
        # A refused build installs no runtime at all, extras included.
        assert render_requirements(files, runtime_requirement=None) == "httpx\n"

    @pytest.mark.parametrize("existing", [None, "httpx\n"])
    def test_refused_runtime_is_recorded_as_the_first_line(self, existing):
        refusal = RuntimeRevisionRefused("RUNTIME_REVISION_MISMATCH", "the app test image records no Mozaiks commit")
        files = {"main.py": "import httpx\n", **({"requirements.txt": existing} if existing else {})}

        rendered = render_requirements(files, runtime_requirement=None, unpinned=refusal)
        assert rendered == f"{unpinned_runtime_comment(refusal)}\nhttpx\n"
        assert recorded_runtime_refusal(rendered).code == "RUNTIME_REVISION_MISMATCH"
        # A later build that pins replaces the comment instead of keeping it.
        repinned = render_requirements({"requirements.txt": rendered}, runtime_requirement=RUNTIME)
        assert repinned == f"{RUNTIME}\nhttpx\n"
        # Rendering a refusal twice keeps one comment.
        again = render_requirements({"requirements.txt": rendered}, runtime_requirement=None, unpinned=refusal)
        assert again == rendered
