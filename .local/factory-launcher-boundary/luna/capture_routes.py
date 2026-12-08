"""Capture-only Reading List provider inventory. No forwarding transport exists."""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import os
import sys
from pathlib import Path

import httpx
import yaml
from ag2 import Agent
from ag2.config.openai.mappers import convert_messages
from ag2.events.input_events import ModelRequest
from ag2.events.types import ModelResponse, ModelMessage

from mozaiksai.control_plane.config import ControlPlaneConfig
from mozaiksai.control_plane.context_graph.assessment import DependencyGraphAssessment
from mozaiksai.control_plane.contracts import ScopeProposal
from mozaiksai.control_plane.implementations.change_classifier import ChangeClassifierResult
from mozaiksai.control_plane.implementations.structured_coding_provider import _ProviderCodingPlan
from mozaiksai.core.adapters.llm_fallback import llm_config_to_ag2_config
from mozaiksai.core.session.build_binding import refinement_model_config
from mozaiksai.core.workflow.agents.factory import _prepare_response_schema_for_agent
from mozaiksai.core.workflow.llm_config import get_llm_config
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs

ROOT = Path("factory_app/workflows")
GATE = Path(".local/saved-selection-qualification/nano_reservation.py")
CAPTURE_URL = "http://capture-only.invalid/v1"
FIXTURE_STATUS = {
    "ValueEngine/ValueInterviewAgent": "opening and single Reading List continuation proved separately",
    "ValueEngine/ResearchAgent": "missing ResearchAgent response and joined transcript",
    "ValueEngine/GapAnalysisAgent": "commerce planning fixture only; no Reading List ConceptBlueprint",
    "AppReview/ReviewAgent": "one review tool round previously serialized; no joined review/edit transcript",
    "refinement/ScopeProposer": "synthetic selected-worker output previously validated",
    "refinement/CodingWorker": "synthetic selected-worker output previously validated",
}
AUXILIARY = {
    "classifier": ("ChangeClassifier", ChangeClassifierResult),
    "dependency_graph": ("DependencyGraphAgent", DependencyGraphAssessment),
    "scope": ("ScopeProposer", ScopeProposal),
    "coding": ("CodingWorker", _ProviderCodingPlan),
}


def load_yaml(path):
    return (yaml.safe_load(path.read_text()) or {}) if path.is_file() else {}


def strict_envelope():
    tree = ast.parse(GATE.read_text())
    rule = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_standard_chat")
    scope = {"MODEL": "gpt-5-nano", "OUTPUT": 4096}
    exec(compile(ast.Module([rule], []), str(GATE), "exec"), scope)
    return scope["_standard_chat"]


def signature_only(workflow, spec):
    path = ROOT / workflow / spec["file"]
    if not path.is_file():
        path = ROOT / workflow / "tools" / spec["file"]
    function = next(node for node in ast.parse(path.read_text()).body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == spec["function"])
    if function.args.args and function.args.args[-1].arg == "context_variables":
        if len(function.args.defaults) > 0:
            function.args.defaults.pop()
        function.args.args.pop()
    function.body = [function.body[0], ast.parse('raise AssertionError("capture must never run tools")').body[0]]
    scope = {"Any": __import__("typing").Any}
    module = ast.fix_missing_locations(ast.Module(
        [ast.parse("from __future__ import annotations").body[0], function], []
    ))
    exec(compile(module, str(path), "exec"), scope)
    return scope[function.name]


def matches(spec, actor):
    owners = spec.get("agent", spec.get("caller"))
    return actor in owners if isinstance(owners, list) else actor == owners


async def capture(row, llm_config, response_schema, signatures, history=False):
    forwarded = []
    allows = strict_envelope()

    def inert(request):
        if request.url.host != "capture-only.invalid":
            raise AssertionError("unapproved destination")
        body = json.loads(request.content)
        if history:
            events = [
                ModelRequest.ensure_request(["Synthetic kickoff"]),
                ModelResponse(ModelMessage("Synthetic previous reply")),
                ModelRequest.ensure_request(["Synthetic complete reading-list brief"]),
            ]
            body["messages"] = convert_messages(["Synthetic instructions"], events, None)
        forwarded.append({
            "path": request.url.path,
            "model": body.get("model"),
            "output_bounds": {name: body[name] for name in ("max_tokens", "max_completion_tokens", "max_output_tokens") if name in body},
            "stream": body.get("stream", False),
            "response_schema": body.get("response_format", {}).get("json_schema", {}).get("name"),
            "tool_types": [tool.get("type") for tool in body.get("tools", [])],
            "roles": [message["role"] for message in body.get("messages", [])],
            "strict_tool_free_shape": allows(body),
        })
        return httpx.Response(418, json={"error": {"message": "Capture ended", "type": "invalid_request_error"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(inert), trust_env=False) as client:
        model_config = llm_config_to_ag2_config(llm_config).copy(http_client=client, max_retries=0)
        try:
            async with Agent("CaptureAgent", "Synthetic instructions", config=model_config,
                             tools=signatures, response_schema=response_schema).run("Synthetic brief") as run:
                await run.result()
        except Exception as error:
            if not forwarded:
                row["capture_error_type"] = type(error).__name__
        else:
            raise AssertionError("capture must terminate the model request")
    if forwarded:
        assert len(forwarded) == 1
        row["capture"] = forwarded[0]
        row["capture_kind"] = "serializer with representative inputs, not dispatched workflow"
        if history:
            row["capture_kind"] += "; conversation roles added by real AG2 mapper"
    assert client.is_closed


async def main():
    registry = json.loads((ROOT / "extended_orchestration/extension_registry.json").read_text())
    journey = next(item for values in registry.values() if isinstance(values,list)
                   for item in values if isinstance(item,dict) and item.get("id")=="build")
    workflows = [step_workflow for step in journey["steps"] for step_workflow in step.get("workflows", [])]
    workflows.append("AppReview")
    result = {"build_steps":journey["steps"], "rows":[], "task_batches":{}}
    selected = refinement_model_config("openai")
    transport = {**selected, "api_key": "synthetic-key", "base_url": CAPTURE_URL}
    # Main's selected build path maps the generic ceiling to max_tokens.
    _, build = await get_llm_config(extra_config={"config_list":[transport]}, cache=False)
    for workflow in workflows:
        folder = ROOT / workflow
        declared_tools = load_yaml(folder/"tools.yaml").get("tools", [])
        batches = load_yaml(folder/"extended_orchestration/task_batches.yaml").get("batches", [])
        result["task_batches"][workflow] = [
            {"id": batch["id"], "source": batch.get("source", {}).get("kind"),
             "worker": batch.get("worker", {}).get("mode"), "execution": batch.get("execution", {})}
            for batch in batches
        ]
        if (folder/"structured_outputs.yaml").is_file():
            _, schemas = load_workflow_structured_outputs(workflow)
        else:
            schemas = {}
        for agent in load_yaml(folder/"agents.yaml").get("agents", []):
            name = agent["name"]
            owned = [tool for tool in declared_tools if matches(tool, name)]
            auto = [tool["function"] for tool in owned if tool.get("auto_tool_call")]
            manual = [tool for tool in owned if not auto and not tool.get("auto_tool_call")
                      and tool.get("bind_to_agent") is not False]
            path = f"{workflow}/{name}"
            row = {"route":path, "provider_model": selected["model"],
                   "api": "chat.completions", "local_reply_tool":agent.get("reply_tool"),
                   "declared_manual_functions":[tool["function"] for tool in manual],
                   "automatic_tools":auto,
                   "declared_web_or_shell":[flag for flag in ("web_search","web_fetch","duck_search","sandbox_shell") if agent.get(flag)],
                   "declared_schema":schemas[name].__name__ if schemas.get(name) else None,
                   "factory_retry_middleware":2,
                   "fixture":FIXTURE_STATUS.get(path,"no matched Reading List response verified")}
            result["rows"].append(row)
            if agent.get("reply_tool"):
                row["api"] = "none; local deterministic reply"
                row["provider_model"] = None
                continue
            try:
                resolved = _prepare_response_schema_for_agent(workflow_name=workflow,agent_name=name,
                   agent_config=agent,structured_model_cls=schemas.get(name),llm_config_dict=build)
                signatures = [signature_only(workflow,tool) for tool in manual]
                await capture(row, build, resolved, signatures, history=path=="ValueEngine/ResearchAgent")
            except Exception as error:
                row["capture_error_type"] = type(error).__name__
    raw = load_yaml(Path("factory_app/app/config/refinement_policy.yaml"))
    operator_profile = {**selected,"base_url":CAPTURE_URL,"max_completion_tokens":4096,
                        "max_retries":0,"retry_count":0,"schema_validation_retries":0}
    for capability in AUXILIARY:
        raw["llm_profiles"][raw[capability]["llm_profile"]]["llm_config"] = operator_profile.copy()
    policy = ControlPlaneConfig.model_validate(raw).for_refinement_model("openai")
    for capability,(name,schema) in AUXILIARY.items():
        options = policy.resolve_capability_llm_config(capability)
        row = {"route":f"refinement/{name}","api":"chat.completions","declared_schema":schema.__name__,
               "profile_retry_settings":{k:options.get(k) for k in ("max_retries","retry_count","schema_validation_retries")},
               "fixture":FIXTURE_STATUS.get(f"refinement/{name}","no matched Reading List response verified")}
        result["rows"].append(row)
        await capture(row,{**options,"config_list":[{**options,"api_key":"synthetic-key"}]},schema,[])
    assert len(result["rows"]) >= 30
    captures = {row["route"]:row["capture"] for row in result["rows"] if "capture" in row}
    assert captures["ValueEngine/ResearchAgent"]["roles"]==["system","user","assistant","user"]
    assert captures["refinement/ScopeProposer"]["output_bounds"]=={"max_completion_tokens":4096}
    assert captures["refinement/CodingWorker"]["output_bounds"]=={"max_completion_tokens":4096}
    Path(sys.argv[1]).write_text(json.dumps(result,indent=2)+"\n")
    print("Declared route rows:",len(result["rows"]),"captured:",len(captures),
          "serializer or declaration errors:",sum("capture_error_type" in r for r in result["rows"]),
          "upstream forwards: 0")


if __name__ == "__main__":
    os.environ.update(LLM_PRIMARY_API_TYPE="openai",LLM_PRIMARY_API_KEY="synthetic-key",
                      LLM_MAX_TOKENS="4096",MOZAIKS_LLM_CONFIG_SKIP_MONGO="1")
    asyncio.run(main())
