"""Reading List fixture replay through actual DesignDocs schema, save and review."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from ag2 import Agent

from luna_chat_capture import CAP, ENDPOINT, assert_envelope
from mozaiksai.core.adapters.llm_fallback import llm_config_to_ag2_config
from mozaiksai.core.workflow.agents.factory import _compose_prompt_sections
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs
from tests import test_design_access_policy as access
from tests import test_designdocs_monetization_inventory as inventory

persistence = inventory.persistence
registered_offering_and_review = inventory.registered_offering_and_review
EVIDENCE = "Synthetic fixture comparison: alternative A shares lists by default; alternative B lacks private planning."


def blueprint(evidence):
    models, _ = load_workflow_structured_outputs("ValueEngine")
    return models["ConceptBlueprint"].model_validate({
        "agent_message": "Reading List fixture",
        "app_name": "Reading List",
        "concept_overview": "A signed-in private book list with a short reading plan.",
        "value_proposition": "Readers plan from their own saved books.",
        "target_user": "A reader organizing a private list.",
        "core_features": ["Private saved books", "Reading plan from selected books"],
        "unique_differentiators": [EVIDENCE] if evidence else [],
        "agentic_capabilities": [],
        "brand_intent": None,
        "monetization_intent": None,
    }).model_dump(mode="json")


async def get_typed_candidate(concept, bundle):
    agent_yaml = inventory.yaml.safe_load(Path("factory_app/workflows/DesignDocs/agents.yaml").read_text())
    guidance = _compose_prompt_sections(agent_yaml["agents"][0]["prompt_sections"])
    assert "Do not search if concept_blueprint already contains sufficient competitive evidence." in guidance
    models, _ = load_workflow_structured_outputs("DesignDocs")
    schema = models["DesignDocsBundle"]
    data = schema.model_validate(bundle).model_dump(mode="json")
    attempts = []

    def receive(request):
        body = assert_envelope(request)
        assert not body.get("tools")
        assert body["response_format"]["type"] == "json_schema"
        text = json.dumps(body["messages"])
        assert "Reading List" in text
        assert (EVIDENCE in text) == bool(concept["unique_differentiators"])
        attempts.append(1)
        return httpx.Response(200, json={
            "id": "synthetic-reading-design", "object": "chat.completion", "created": 1,
            "model": "gpt-6-luna", "service_tier": "default",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(data)}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    options = {"api_type": "openai", "model": "gpt-6-luna", "use_responses_api": False,
               "reasoning_effort": "none", "api_key": "synthetic-only",
               "base_url": ENDPOINT, "max_completion_tokens": CAP, "max_retries": 0, "streaming": False}
    async with httpx.AsyncClient(transport=httpx.MockTransport(receive), trust_env=False) as http:
        config = llm_config_to_ag2_config({"config_list": [options], "streaming": False}).copy(http_client=http)
        assert config.max_retries == 0
        reply = await Agent("DesignDocsAgent", guidance, config=config).ask(
            json.dumps({"concept_blueprint": concept}), response_schema=schema,
        )
        result = await reply.content(retries=0)
    assert attempts == [1]
    return result.model_dump(mode="json")


@pytest.mark.parametrize(("evidence", "owner_approves"), [(True, True), (False, False), (False, True)])
def test_reading_list_fixture_review(monkeypatch, persistence, evidence, owner_approves):
    # Reuse the production test's private collection, typed grant and review shapes.
    bundle = access._read_bundle(["get_reports", "list_reports"])
    bundle["surface_map"]["surfaces"][0]["custom_reads"] = []
    bundle = json.loads(json.dumps(bundle).replace("Reports", "Books").replace("reports", "books")
                        .replace("Report", "Book").replace("report", "book"))
    bundle["agent_message"] = "Reading List design fixture."
    bundle["frontend_markdown"] = "# Reading List\n\nPrivate book list."
    bundle["backend_markdown"] = "# Reading List\n\nOwner-scoped books and deterministic reading plans."
    bundle["database_markdown"] = "# Reading List\n\nOnly the signed-in owner can access their books."
    context = inventory._context(monetized=False)
    concept = blueprint(evidence)
    context.set("concept_blueprint", concept)
    typed = asyncio.run(get_typed_candidate(concept, bundle))

    async def review(_, payload, **kwargs):
        persistence[2].assert_not_awaited()
        assert any("books" in line for line in payload["checkpoints"])
        return {"action": "approve" if owner_approves else "request_changes",
                "approved": owner_approves, "review_id": payload["review_id"],
                "rationale": "Synthetic owner review." if owner_approves else "Add competitive evidence."}

    ui = AsyncMock(side_effect=review)
    monkeypatch.setattr(inventory.save_design_doc, "use_ui_tool", ui)
    outcome = inventory._save(context, typed)
    ui.assert_awaited_once()
    if owner_approves:
        assert outcome["outcome"] == "saved", outcome
        persistence[2].assert_awaited_once()
        call = persistence[2].await_args.kwargs
        assert call["input_artifact_kinds"] == ("concept",)
        assert call["summary_payload"]["access_policy_review"]["status"] == "approved"
        assert context.get("design_docs_artifact_version_id") == "reviewed-design"
    else:
        assert outcome["outcome"] == "review_changes", outcome
        assert context.get("design_docs_save_outcome") == "review_changes"
        assert outcome["error"] == "Add competitive evidence."
        persistence[2].assert_not_awaited()
    print(f"evidence={evidence} owner_approves={owner_approves} outcome={outcome['outcome']}")
