from __future__ import annotations

import json

import pytest

from factory_app.workflows.AppGenerator.tools.render_auth_scaffold import materialize_auth_scaffold
from mozaiksai.core.validation import (
    GeneratedAppValidationRequest,
    validate_generated_app_bundle,
)


@pytest.mark.parametrize("line_ending", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
@pytest.mark.parametrize("modified", [False, True], ids=["generated", "modified"])
def test_generated_auth_facade_validation_preserves_source_across_line_endings(
    line_ending: str, modified: bool,
) -> None:
    files = {"app.json": json.dumps({"appId": "auth-lines", "name": "Auth Lines", "authRequired": True})}
    files.update(materialize_auth_scaffold(files))
    adapter = files["ui/auth/authAdapter.js"]
    if modified:
        adapter += "\nexport const modified = true;\n"
    adapter = adapter.replace("\n", line_ending)
    files["ui/auth/authAdapter.js"] = adapter

    result = validate_generated_app_bundle(GeneratedAppValidationRequest(files=files))

    assert result.passed is not modified
    assert files["ui/auth/authAdapter.js"] == adapter
    if modified:
        assert any(
            diagnostic.message.startswith("ui/auth/authAdapter.js must use the generated facade")
            for diagnostic in result.diagnostics
        )


def test_validate_generated_app_bundle_returns_structured_scanner_diagnostics() -> None:
    result = validate_generated_app_bundle(
        GeneratedAppValidationRequest(
            files={
                "modules/checkout/backend/service.py": "import payment_provider\n",
            }
        )
    )

    assert result.passed is False
    assert result.diagnostics
    assert result.diagnostics[0].code == "generated_bundle_contract_failed"
    assert result.diagnostics[0].path == "modules/checkout/backend/service.py"


def test_validate_generated_app_bundle_reports_page_contract_warnings() -> None:
    result = validate_generated_app_bundle(
        GeneratedAppValidationRequest(
            files={},
            pages=[
                {
                    "name": "orders",
                    "page_type": "record_list",
                    "sections": [
                        {"primitive": "DataTable", "api_endpoint": "/api/modules/orders/list?bad=1"}
                    ],
                }
            ],
        )
    )

    assert any(
        diagnostic.code == "page_schema_contract_warning"
        and "api_endpoint" in diagnostic.message
        for diagnostic in result.diagnostics
    )


def test_validate_generated_app_bundle_reports_build_task_dependency_errors() -> None:
    result = validate_generated_app_bundle(
        GeneratedAppValidationRequest(
            files={},
            build_tasks=[
                {
                    "task_id": "checkout",
                    "task_type": "module_contract",
                    "depends_on": ["missing"],
                }
            ],
        )
    )

    assert result.passed is False
    assert any(
        diagnostic.code == "build_task_dependency_invalid"
        and "missing" in diagnostic.message
        for diagnostic in result.diagnostics
    )
