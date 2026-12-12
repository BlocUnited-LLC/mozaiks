import json
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from mozaiksai.control_plane.contracts import CodingWorkerRequest
from mozaiksai.control_plane.implementations.refinement_router import (
    ChangeClass,
    ChangeIntent,
    ImpactSet,
    RefinementRequest,
    RefinementTriggerRouteResolver,
)
from mozaiksai.control_plane.implementations.structured_coding_provider import (
    StructuredOutputCodingProvider,
)
from mozaiksai.core.artifacts.models import RefinementRequestPayload
from mozaiksai.core.artifacts.refinement_evidence import RefinementEvidence


@pytest.mark.parametrize("first, second", [("artifacts", "app_context"), ("app_context", "artifacts")])
def test_evidence_does_not_depend_on_package_import_order(first, second):
    subprocess.run(
        [sys.executable, "-c", f"import mozaiksai.core.{first}; import mozaiksai.core.{second}"],
        check=True,
    )


@pytest.mark.asyncio
async def test_approved_research_and_discovery_reach_exact_coding_prompt(monkeypatch):
    packets = []
    for source in ("research", "discovery"):
        fields = dict(schema_version="mozaiks.refinement_evidence.v1", source=source,
                      source_id=f"{source}-record", baseline_build_id="build-a",
                      observation=f"Saved {source} observation", acceptance_check="Identify the reviewer.")
        packets.append({**fields, "sha256": RefinementEvidence.digest(fields)})
    approved = {"build_family": "app_bundle", "build_record_id": "build-a", "evidence_approval_id": "review:1",
                "raw_user_request": "Show the assigned reviewer.", "build_evidence": packets}
    request = RefinementRequest.model_validate(approved)
    persisted = RefinementRequestPayload.model_validate(request.model_dump())
    assert [item.model_dump() for item in persisted.build_evidence] == packets
    with pytest.raises(ValidationError, match="approved digest"):
        RefinementRequest.model_validate({
            **approved, "build_evidence": [{**packets[0], "observation": "Changed after review"}]})
    with pytest.raises(ValidationError, match="different baseline"):
        RefinementRequest.model_validate({**approved, "build_record_id": "build-b"})
    resolver = object.__new__(RefinementTriggerRouteResolver)
    monkeypatch.setattr(resolver, "_current_app_context_seed", AsyncMock(return_value={}))
    decision = await resolver._build_context_seed(
        request=request, change_intent=ChangeIntent(change_class=ChangeClass.PATCH, rationale="Scoped copy change"),
        impact_set=ImpactSet())
    coding = CodingWorkerRequest(app_id="app-a", build_family="app_bundle",
                                 build_record_id="build-a", change_class="patch", context_seed=decision)
    prompt = StructuredOutputCodingProvider._build_user_prompt(request=coding, control_plane_context={})
    payload, _ = json.JSONDecoder().raw_decode(prompt.split("payload_json:\n", 1)[1])
    assert payload["build_evidence"] == packets
