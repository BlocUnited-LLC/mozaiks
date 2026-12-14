from __future__ import annotations

import importlib
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from factory_app.workflows.AppGenerator.tools.app_backend_admin_codegen import (
    build_app_backend_admin_code_files,
)
from factory_app.workflows.AppGenerator.tools.app_backend_admin_contract import (
    validate_app_backend_admin_config,
)
from factory_app.workflows.AppGenerator.tools.assembly_phase import _merge_code_files
from factory_app.workflows.AppGenerator.tools.code_file_utils import (
    extract_code_file_map_from_payload,
)


def _valid_admin_config() -> dict:
    return {
        "schema_version": "mozaiks.admin.app_backend.v1",
        "panels": [
            {
                "id": "app.access",
                "label": "Access",
                "section": "access",
                "order": 10,
                "renderer": "builtin",
                "builtin_panel": "users",
                "permissions": ["admin.access.read"],
            },
            {
                "id": "billing.summary",
                "label": "Billing",
                "section": "billing",
                "order": 20,
                "renderer": "schema",
                "layout": "full-width",
                "sections": [
                    {
                        "id": "billing-table",
                        "primitive": "DataTable",
                        "config": {
                            "api_endpoint": "/api/admin/billing",
                            "columns": [{"key": "plan", "label": "Plan"}],
                        },
                    }
                ],
            },
        ],
    }


def _write_package_file(root: Path, relative_path: str, content: str) -> None:
    target = root / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


@patch.dict(sys.modules)
def test_build_app_backend_admin_code_files_produces_importable_surface(tmp_path: Path, monkeypatch) -> None:
    raw = _valid_admin_config()
    raw["panels"][0]["label"] = """Access 'team' "roles"\n{{ missing }} {% include 'other.py' %}"""
    raw["panels"][1]["sections"][0]["config"]["data"] = [
        "C:\\files\\admin.py", "'''\nraise RuntimeError()\n'''", "café", 12.5, True, None,
    ]
    expected = validate_app_backend_admin_config(raw).model_dump(mode="python", exclude_none=True)
    code_files = build_app_backend_admin_code_files(raw)
    file_map = {entry["filename"]: entry["content"] for entry in code_files}

    assert set(file_map) == {"services/admin_config.py", "services/routes/admin.py"}
    assert all(content.endswith("\n") for content in file_map.values())
    assert file_map["services/admin_config.py"].startswith("_ADMIN_CONFIG = ")
    assert build_app_backend_admin_code_files(raw) == code_files

    app_root = tmp_path / "app"
    _write_package_file(app_root, "__init__.py", "")
    _write_package_file(app_root, "services/__init__.py", "")
    _write_package_file(app_root, "services/routes/__init__.py", "")
    for filename, content in file_map.items():
        _write_package_file(app_root, filename, content)

    monkeypatch.syspath_prepend(str(tmp_path))
    for module_name in [
        "app",
        "app.services",
        "app.services.admin_config",
        "app.services.routes",
        "app.services.routes.admin",
    ]:
        sys.modules.pop(module_name, None)

    admin_config_module = importlib.import_module("app.services.admin_config")
    assert admin_config_module.get_admin_config() == expected

    route_module = importlib.import_module("app.services.routes.admin")
    app = FastAPI()
    app.include_router(route_module.router)

    with TestClient(app) as client:
        response = client.get("/api/admin/config")

    assert response.status_code == 200
    assert response.json() == expected


@pytest.mark.parametrize("invalid", [object(), float("nan"), float("inf")])
def test_split_admin_rejects_non_literal_nested_data(invalid) -> None:
    raw = _valid_admin_config()
    raw["panels"][1]["sections"][0]["config"]["data"] = [invalid]
    with pytest.raises(ValueError, match="finite JSON data"):
        build_app_backend_admin_code_files(raw)


def test_extract_code_file_map_prefers_typed_app_backend_admin_config() -> None:
    payload = {
        "mode": "app_backend_admin_surface",
        "app_backend_admin_config": _valid_admin_config(),
        "code_files": [
            {
                "filename": "services/admin_config.py",
                "content": "BROKEN",
            }
        ],
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert "BROKEN" not in file_map["services/admin_config.py"]
    assert "mozaiks.admin.app_backend.v1" in file_map["services/admin_config.py"]
    assert "get_admin_config" in file_map["services/admin_config.py"]
    assert "APIRouter" in file_map["services/routes/admin.py"]
    assert "/api/admin" in file_map["services/routes/admin.py"]


def test_assembly_phase_materializes_split_admin_surface_from_typed_payload() -> None:
    merged = _merge_code_files(
        [
            {
                "mode": "app_backend_admin_surface",
                "app_backend_admin_config": _valid_admin_config(),
                "code_files": [],
            }
        ]
    )

    file_map = {entry["filename"]: entry["content"] for entry in merged}

    assert set(file_map) == {"services/admin_config.py", "services/routes/admin.py"}
    assert "mozaiks.admin.app_backend.v1" in file_map["services/admin_config.py"]
    assert "get_admin_config" in file_map["services/admin_config.py"]
    assert "APIRouter" in file_map["services/routes/admin.py"]

