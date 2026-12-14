"""A contract file in code_files must have its typed module_contract field set.

A live build died on this after three identical attempts:

    module_contract.events_yaml is null but raw output emits
    modules/habit_management_module/contracts/events.yaml

The guard is load-bearing, not a consistency nicety. Typed fields are
materialized - action schemas compiled by _materialize_schema_contract, event
entries normalized - and a raw contracts/*.yaml entry in code_files bypasses
every bit of that. Accepting the raw file would ship a contract that never went
through the typed pipeline.

ConfigMiddlewareAgent now supplies each manifest through its typed field
alone. Extraction also checks internal file lists during replay. A null
companion skips an empty duplicate and rejects a populated one. The required
module.yaml always needs a typed value.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from mozaiksai.core.workflow.generator_support.code_files import (
    extract_code_file_map_from_payload,
)

ROOT = Path(__file__).resolve().parents[1]


def _payload(events_yaml, include_raw_file: bool) -> dict:
    payload: dict = {
        "module_contract": {
            "module_id": "habits",
            "module_yaml": {"module": {"id": "habits"}},
            "events_yaml": events_yaml,
        }
    }
    if include_raw_file:
        payload["code_files"] = [
            {"path": "modules/habits/contracts/events.yaml", "content": "events: []\n"}
        ]
    return payload


def test_a_raw_contract_file_with_a_null_field_is_dropped() -> None:
    files = extract_code_file_map_from_payload(_payload(None, include_raw_file=True))

    assert "modules/habits/contracts/events.yaml" not in files
    assert "modules/habits/module.yaml" in files


def test_a_raw_module_yaml_with_a_null_field_says_what_to_do() -> None:
    """module.yaml is required, so its null field is still an error, and the
    message must be actionable: three identical retries followed one that was
    not."""
    payload = {
        "module_contract": {"module_id": "habits", "module_yaml": None},
        "code_files": [{"path": "modules/habits/module.yaml", "content": "module: {id: habits}\n"}],
    }
    with pytest.raises(ValueError) as error:
        extract_code_file_map_from_payload(payload)

    message = str(error.value)
    assert "module_contract.module_yaml is null but raw output emits modules/habits/module.yaml" in message
    assert "set it there" in message
    assert "skips schema materialization" in message


def test_the_typed_field_alone_is_accepted() -> None:
    files = extract_code_file_map_from_payload(
        _payload({"events": []}, include_raw_file=False)
    )

    assert "modules/habits/contracts/events.yaml" in files


def test_a_null_field_with_no_raw_file_is_fine() -> None:
    """A module with no events declares null and emits nothing."""
    files = extract_code_file_map_from_payload(_payload(None, include_raw_file=False))

    assert "modules/habits/contracts/events.yaml" not in files


def test_the_guard_records_why_it_exists() -> None:
    """It read as arbitrary for want of one comment."""
    source = (ROOT / "mozaiksai/core/workflow/generator_support/code_files.py").read_text(
        encoding="utf-8"
    )

    assert "bypasses every bit of that" in source


def test_worker_prompt_and_schema_require_typed_manifests_without_raw_copies() -> None:
    root = ROOT / "factory_app/workflows/AppGenerator"
    roster = yaml.safe_load((root / "agents.yaml").read_text(encoding="utf-8"))
    worker = next(agent for agent in roster["agents"] if agent["name"] == "ConfigMiddlewareAgent")
    prompt = "\n".join(section["content"] for section in worker["prompt_sections"])
    assert "Supply each contract once in its typed field" in prompt
    assert "Set every unneeded or unowned companion manifest to null" in prompt

    models = yaml.safe_load((root / "structured_outputs.yaml").read_text(encoding="utf-8"))["models"]
    fields = models["ConfigMiddlewareOutput"]["fields"]
    assert "module_contract" in fields
    assert "code_files" not in fields


def test_an_absent_field_is_treated_as_null() -> None:
    """The strict structured output always carries every key, so only a
    hand-built bundle can omit one. A raw companion file must not slip past the
    guard on that alone - once the companion is an optional owned path, nothing
    downstream would catch it."""
    payload = {
        "module_contract": {"module_id": "habits", "module_yaml": {"module": {"id": "habits"}}},
        "code_files": [{"path": "modules/habits/contracts/events.yaml", "content": "events: []\n"}],
    }

    assert "modules/habits/contracts/events.yaml" not in extract_code_file_map_from_payload(payload)
