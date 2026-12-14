from __future__ import annotations

from functools import cache
from math import isfinite
from pprint import pformat
from typing import Any

from jinja2 import Environment, StrictUndefined, Template

from factory_app.workflows._shared.hook_utils import workflow_context_path
from factory_app.workflows.AppGenerator.tools.app_backend_admin_contract import (
    ADMIN_CONFIG_PATH,
    ADMIN_ROUTE_PATH,
    validate_app_backend_admin_config,
)


@cache
def _admin_templates() -> tuple[Template, str]:
    root = workflow_context_path("AppGenerator", "templates", "services")
    environment = Environment(undefined=StrictUndefined, keep_trailing_newline=True)
    environment.globals.clear()
    config = environment.from_string((root / "admin_config.py.j2").read_text(encoding="utf-8"))
    return config, (root / "routes/admin.py").read_text(encoding="utf-8")


def _is_plain_data(value: Any) -> bool:
    # Schema panels allow arbitrary nested values. Never embed object reprs as Python source.
    if type(value) is dict:
        return all(type(key) is str and _is_plain_data(item) for key, item in value.items())
    if type(value) is list:
        return all(_is_plain_data(item) for item in value)
    if type(value) is float:
        return isfinite(value)
    return value is None or type(value) in (str, bool, int)


def build_app_backend_admin_code_files(raw: Any) -> list[dict[str, str]]:
    """Render the canonical split service admin surface from typed config."""

    config = validate_app_backend_admin_config(raw)
    payload = config.model_dump(mode="python", exclude_none=True)
    if not _is_plain_data(payload):
        raise ValueError("App backend admin config must contain only finite JSON data")
    template, route = _admin_templates()
    return [
        {
            "filename": ADMIN_CONFIG_PATH,
            "content": template.render(config_literal=pformat(payload, sort_dicts=False, width=100)),
        },
        {"filename": ADMIN_ROUTE_PATH, "content": route},
    ]


__all__ = ["build_app_backend_admin_code_files"]

