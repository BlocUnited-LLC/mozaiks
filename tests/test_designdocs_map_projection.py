"""Factory projections of a typed DesignDocs bundle preserve the authored design."""

from pathlib import Path

import pytest
import yaml

from factory_app.workflows.DesignDocs.tools.save_design_doc import _inject_backend_surface_map
from tests import test_designdocs_live_platform_auth_replay as auth
from tests import test_designdocs_live_platform_identity_replay as identity
from tests import test_designdocs_monetization_inventory as inventory

persistence = inventory.persistence
approve_replay_concept = inventory.approve_replay_concept
registered_offering_and_review = inventory.registered_offering_and_review

HEADING = "## Surface Realization Map"
MAP = {"surfaces": [{"surface_id": "journal", "notes": "Retain ``` in labels"}]}


def test_prompt_requests_typed_design_once():
    root = Path(__file__).parents[1] / "factory_app/workflows/DesignDocs"
    agent = yaml.safe_load((root / "agents.yaml").read_text(encoding="utf-8"))["agents"][0]
    prompt = "\n".join(part["content"] for part in agent["prompt_sections"])
    assert "ui_schema_yaml" not in prompt
    assert "ui_schema YAML" not in prompt
    assert "Emit one typed `surface_map`" in prompt
    assert "The save tool renders the UI Schema YAML" in prompt
    assert "Omit the Surface Realization Map section" in " ".join(prompt.split())


@pytest.mark.parametrize(("save", "index"), [
    *((identity._save_attempt, i) for i in range(4)),
    *((auth._save_attempt, i) for i in range(2)),
])
def test_archived_design_saves_one_normalized_map(persistence, save, index, approve_replay_concept):
    store, _, summary = persistence
    context, result = save(index, approve_replay_concept)
    assert result["outcome"] == "saved", result
    saved = {call.kwargs["kind"]: call.kwargs for call in store.upsert_design_doc.await_args_list}
    backend = saved["backend"]["content"]
    assert backend.count("Surface Realization Map") == 1
    assert backend.count(HEADING) == 1
    payload = summary.await_args.kwargs["summary_payload"]
    projected = backend.split(HEADING, 1)[1].split("```yaml\n", 1)[1].split("\n```", 1)[0]
    assert yaml.safe_load(projected) == {"surface_map": payload["surface_map"]}
    assert backend == payload["backend_markdown"] == context.get("backend_design_document")
    assert saved["backend"]["extra_fields"]["access_policy"] == payload["access_policy"]
    assert saved["backend"]["extra_fields"]["access_policy_review"] == payload["access_policy_review"]
    ui = yaml.safe_load(saved["ui_schema"]["content"])
    assert ui["surface_map"] == payload["surface_map"]
    assert ui["pages"] == payload["experience_spec"]["pages"]
    assert _inject_backend_surface_map(backend, payload["surface_map"]) == backend.rstrip()


@pytest.mark.parametrize("heading", [
    "### Surface Realization Map", "# SURFACE REALIZATION MAP", "  #### Surface Realization Map ##",
])
@pytest.mark.parametrize("fence", ["```yaml", "~~~~YML"])
def test_deduplicate_only_owned_blocks_and_preserve_other_sections(heading, fence):
    block = f"{heading}\n\n{fence}\n---\n# Example\nsurfaces: [stale]\n{fence.rstrip('yamlYML')}"
    sample = f"````md\n{HEADING}\n```yaml\nsurface_map: example\n```\n````"
    prose = "## Decisions\nLeave `surface_map` unchanged.\n\n```yaml\nexample: keep\n```"
    doc = f"# Design\n{sample}\n\n{block}\n\n{prose}\n\n{block}\n\n## Actions\nKeep me."
    saved = _inject_backend_surface_map(doc, MAP)
    assert sample in saved and prose in saved and saved.endswith("## Actions\nKeep me.")
    assert "stale" not in saved
    assert saved.count(HEADING) == 2  # One literal example and one rendered map.
    assert saved.count("surface_id: journal") == 1
    assert _inject_backend_surface_map(saved, MAP) == saved


@pytest.mark.parametrize("tail", ["", "~~~", "``", "## Actions\n```python\nrun()\n```"])
def test_unclosed_map_cannot_consume_a_following_section(tail):
    doc = f"# Design\n{HEADING}\n```yaml\nsurface_map: {{}}\n{tail}"
    with pytest.raises(ValueError, match="fence"):
        _inject_backend_surface_map(doc, MAP)


def test_nested_example_data_is_not_a_generated_map():
    sample = "```yaml\nnotes:\n  surfaces: [example]\n```"
    doc = f"# Design\n\n{HEADING}\n\n{sample}\n\n## Operations\nKeep this."
    saved = _inject_backend_surface_map(doc, MAP)
    assert saved.endswith(f"{sample}\n\n## Operations\nKeep this.")
    assert saved.count(HEADING) == 1
    assert _inject_backend_surface_map(saved, MAP) == saved


def test_unclosed_map_routes_back_to_design_before_any_persistence(persistence):
    store, _, summary = persistence
    context = inventory._context(monetized=False)
    bundle = inventory._bundle(pricing=False)
    bundle["backend_markdown"] += f"\n\n{HEADING}\n```yaml\nsurface_map: {{}}\n## Actions\nKeep me."
    result = inventory._save(context, bundle)
    assert result["outcome"] == "revise"
    assert "fence" in context.get("design_docs_save_feedback")
    store.upsert_design_doc.assert_not_awaited()
    summary.assert_not_awaited()
