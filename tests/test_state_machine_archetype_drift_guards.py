"""Drift guards for the state_machine module behavior pattern.

These tests protect the state_machine guidance in module_archetypes.yaml: it
maps to a runtime-supported module.type, its lifecycle tick reports errors,
the tick runs in-process through a module startup_service, and provider
scheduler provisioning stays outside the generated app bundle.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKSPACE = Path(__file__).resolve().parents[1]
MODULE_ARCHETYPES = (
    WORKSPACE / "factory_app" / "build_context" / "AppGenerator" / "module_archetypes.yaml"
)


def _read_yaml(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


# ---------------------------------------------------------------------------
# State machine archetype contract — module_archetypes.yaml
# ---------------------------------------------------------------------------

def _state_machine_pattern() -> dict:
    archetypes = _read_yaml(MODULE_ARCHETYPES)
    return archetypes["behavior_patterns"]["state_machine"]


def test_state_machine_behavior_pattern_key_exists() -> None:
    """module_archetypes.yaml must preserve state_machine as behavior guidance,
    not as a runtime module.type value.
    """
    archetypes = _read_yaml(MODULE_ARCHETYPES)
    assert "state_machine" in archetypes.get("behavior_patterns", {})
    assert "state_machine" not in archetypes.get("archetypes", {})


def test_state_machine_behavior_pattern_maps_to_supported_module_type() -> None:
    """state_machine guidance must map to a runtime-supported module.type."""
    sm = _state_machine_pattern()
    assert sm["canonical_module_type"] == "workflow"
    constraints = " ".join(str(item) for item in sm["hard_constraints"])
    assert "state_machine" in constraints
    assert "module.type" in constraints


def test_state_machine_behavior_pattern_requires_errors_key_in_tick_result() -> None:
    """State-machine tick guidance must require an errors key in the result dict."""
    spec_text = yaml.dump(_state_machine_pattern())
    assert "errors" in spec_text


def test_state_machine_behavior_pattern_keeps_provider_jobs_operator_owned() -> None:
    """Generated app bundles do not own provider-specific scheduler provisioning."""
    spec_text = yaml.dump(_state_machine_pattern())
    assert "operator or hosted deployment" in spec_text
    assert "outside the authentication scaffold or generated app bundle" in " ".join(spec_text.split())


def test_state_machine_behavior_pattern_delivers_tick_through_startup_service() -> None:
    """The lifecycle tick runs in-process; no standalone cron script is described."""
    spec_text = yaml.dump(_state_machine_pattern())
    assert "startup_service" in spec_text
    assert "cron" not in spec_text
