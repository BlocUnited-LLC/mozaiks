"""Role grants cross an explicit draft-bound review before Factory may use them."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows.DesignDocs.tools import save_design_doc
from mozaiksai.core.workflow.context.authority import build_context_authority_policy
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.design_access_policy import (
    access_policy_sha256,
    resolve_design_access_policy,
)
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs
from tests import test_designdocs_capability_ownership as ownership
from tests import test_designdocs_monetization_inventory as inventory

persistence = inventory.persistence


def _bundle():
    bundle = inventory._bundle(pricing=False)
    bundle["data_contract"]["surfaces"][0]["collections"] = [
        {**ownership._collection("reports", "reports"), "entity": "Report"},
    ]
    bundle["access_policy"] = {
        "roles": [{"role_id": "coordinator", "label": "Coordinator", "description": "People maintaining shared reports."}],
        "grants": [{"role_id": "coordinator", "collection": "reports", "actions": [
            "create_report", "update_report", "delete_report",
        ]}],
    }
    return bundle


def _approve(monkeypatch, persistence, *, action="approve", overrides=None, actions=None, label="Coordinator"):
    async def respond(_tool_id, payload, **kwargs):
        # Saving, downstream state, and artifact authority must all wait for review.
        persistence[1].assert_not_called()
        persistence[2].assert_not_awaited()
        assert kwargs["chat_id"] == "pricing_chat"
        assert kwargs["workflow_name"] == "DesignDocs"
        expected_actions = actions or ["create_report", "update_report", "delete_report"]
        assert f"{label} may {', '.join(expected_actions)} on reports." in payload["checkpoints"]
        readable = ", ".join(action.replace("_", " ") for action in expected_actions)
        assert f"{label} can {readable} in reports." in payload["permissions_breakdown"]["access"]
        assert all(item["payload"]["review_id"] == payload["review_id"] for item in payload["actions"])
        return {
            "action": action, "approved": action == "approve", "review_id": payload["review_id"],
            "rationale": f"Only people holding the {label} role should have these grants.", **(overrides or {}),
        }
    ui = AsyncMock(side_effect=respond)
    monkeypatch.setattr(save_design_doc, "use_ui_tool", ui)
    return ui


def _record(summary):
    return {
        "app_id": "reports-app", "build_family": "design_docs", "build_key": "design_docs",
        "source_workflow": "DesignDocs", "lifecycle_status": "current",
        "commit_metadata": {"author_user_id": "owner", "metadata": {"summary_payload": summary}},
    }


def _approved_context(monkeypatch, persistence):
    context = ownership._context(managed=False)
    _approve(monkeypatch, persistence)
    result = inventory._save(context, _bundle())
    assert result["outcome"] == "saved", result
    summary = persistence[2].await_args.kwargs["summary_payload"]
    context.set("design_docs_artifact", _record(deepcopy(summary)))
    return context, summary


def test_action_button_requires_a_callable_write_before_design_approval(monkeypatch, persistence):
    context = ownership._context(managed=False)
    ui = _approve(monkeypatch, persistence)
    bundle = _bundle()
    page = bundle["experience_spec"]["pages"][0]
    write = {"label": "Edit", "action_type": "submit", "data_source": {"module_id": "reports", "action_id": "update_report"}}
    section = {"id": "edit", "primitive": "ActionButton", "intent": "Edit the report", "config_hint": json.dumps(write)}
    page["sections"].append(section)

    rejected = inventory._save(context, bundle)
    assert rejected["outcome"] == "revise"
    assert f"{page['route']} section 'edit'" in rejected["error"] and "actions[]" in rejected["error"]
    ui.assert_not_awaited()
    persistence[2].assert_not_awaited()

    section["config_hint"] = json.dumps({"actions": [write]})
    accepted = inventory._save(context, bundle)
    assert accepted["outcome"] == "saved", accepted
    ui.assert_awaited_once()


def test_design_model_preserves_typed_access_policy():
    models, _ = load_workflow_structured_outputs("DesignDocs")
    bundle = _bundle()
    parsed = models["DesignDocsBundle"].model_validate(bundle).model_dump(mode="json")
    assert parsed["access_policy"] == bundle["access_policy"]
    bundle["access_policy"]["grants"][0]["actions"] = "*"
    with pytest.raises(ValueError):
        models["DesignDocsBundle"].model_validate(bundle)


def test_design_read_guidance_keeps_explicit_policy_and_canonical_wire_contract():
    path = inventory.ROOT / "factory_app/workflows/DesignDocs/agents.yaml"
    agent = yaml.safe_load(path.read_text(encoding="utf-8"))["agents"][0]
    sections = {section["id"]: " ".join(section["content"].split()) for section in agent["prompt_sections"]}
    policy = sections["access_policy"]
    assert "cover both list_<collection> and get_<collection>" in policy
    assert "A custom read grant does not grant either canonical read" in policy
    assert "cover all three canonical writes" in policy
    # A design that keeps members from editing or deleting must still assign those writes.
    assert "grant the update and delete writes to the role that administers the records" in policy
    assert "submitter may receive create_<entity> while the approver receives update_<entity> and delete_<entity>" in policy
    assert "omission cannot make an update or delete public" not in policy
    assert "never inherit read authority from write grants" in policy
    assert "Without explicit canonical read grants" in policy
    all_guidance = " ".join(sections.values())
    assert "Constructed get takes the required string input `id` and returns `item`" in all_guidance
    assert "Do not promise a service-only role check on a code-constructed read" in all_guidance


def test_design_action_guidance_distinguishes_collection_reads_from_entity_writes():
    path = inventory.ROOT / "factory_app/workflows/DesignDocs/agents.yaml"
    agent = yaml.safe_load(path.read_text(encoding="utf-8"))["agents"][0]
    policy = next(section["content"] for section in agent["prompt_sections"] if section["id"] == "access_policy")
    models, _ = load_workflow_structured_outputs("DesignDocs")
    description = models["DesignAccessGrant"].model_fields["actions"].description
    for guidance in (policy, description):
        assert "project_updates" in guidance and "ProjectUpdate" in guidance
        for action in ("get_project_updates", "list_project_updates", "create_project_update",
                       "update_project_update", "delete_project_update"):
            assert action in guidance
    assert "counted across grant rows rather than per row" in description


def test_unknown_read_feedback_reaches_next_declared_prompt_without_authorizing(monkeypatch, persistence):
    from mozaiksai.core.workflow.agents.factory import _compose_prompt_sections
    from mozaiksai.core.workflow.execution.middleware import (
        MozaiksPromptMiddleware,
        _resolve_import,
        load_prompt_middleware_entries,
    )

    # Same naming error as the live get_note grant: reads retain the collection.
    bundle = _read_bundle(["list_reports", "get_report"])
    original = deepcopy(bundle)
    context = ownership._context(managed=False)
    ui = AsyncMock()
    monkeypatch.setattr(save_design_doc, "use_ui_tool", ui)
    result = inventory._save(context, bundle)
    assert result["outcome"] == "revise"
    feedback = context.get("design_docs_save_feedback")
    assert result["error"] == feedback
    assert "action 'get_report' is not an approved action of 'reports'" in feedback
    # The live repair dropped such a read instead of renaming it; the rejection names the fix.
    assert "Use the canonical 'get_reports' instead of 'get_report'." in feedback
    assert bundle == original
    assert context.get("design_docs_save_attempts") == 1
    assert context.get("access_policy") is None
    ui.assert_not_awaited()
    persistence[1].assert_not_called()
    persistence[2].assert_not_awaited()

    workflow_dir = inventory.ROOT / "factory_app/workflows/DesignDocs"
    agent = yaml.safe_load((workflow_dir / "agents.yaml").read_text(encoding="utf-8"))["agents"][0]
    config = yaml.safe_load((workflow_dir / "context_variables.yaml").read_text(encoding="utf-8"))
    variables = config["agents"]["DesignDocsAgent"]["variables"]
    assert "design_docs_save_feedback" in variables
    hooks = []
    for entry in load_prompt_middleware_entries("DesignDocs", base_path=str(workflow_dir.parent)):
        if entry.get("agent") not in ("DesignDocsAgent", "all"):
            continue
        hook, _ = _resolve_import("DesignDocs", entry.get("filename"), entry["function"], workflow_dir)
        assert hook is not None
        hooks.append(hook)
    runner = object.__new__(MozaiksPromptMiddleware)
    runner._middleware_functions = hooks
    runner._agent_name = "DesignDocsAgent"
    runner._base_system_message = _compose_prompt_sections(agent["prompt_sections"])
    # The feedback is the repair turn's newest input (statusbar), not a prompt context value.
    middleware = yaml.safe_load((workflow_dir / "middleware.yaml").read_text(encoding="utf-8"))
    statusbar = {entry["agent"]: entry["variables"] for entry in middleware["statusbar_middleware"]}
    assert statusbar["DesignDocsAgent"] == ["refinement_request", "design_docs_owner_feedback", "design_docs_save_feedback"]
    runner._context_bridge = context
    runner._context_exposures = []
    runner._context_variables = [key for key in variables if key not in statusbar["DesignDocsAgent"]]
    prompt = asyncio.run(runner._run_prompt_middleware(SimpleNamespace(variables={})))
    # The system message leads with the rejection, once.
    lead, _, rest = prompt.partition("\n\n")
    assert lead.startswith("[REPAIR REQUIRED]\nYour previous design bundle was not saved. Reason:\n")
    assert feedback in lead and feedback not in rest
    assert prompt.count("[REPAIR REQUIRED]") == 1
    assert "Approved actions: ['create_report', 'delete_report', 'get_reports', 'list_reports', " \
           "'summarize_reports', 'update_report']" in feedback


@pytest.mark.parametrize("outcome,feedback,leads", [
    ("revise", "access_policy for 'notes' omits canonical write grants ['delete_note']", True),
    ("review_changes", "Owner asked to restrict deletes to coordinators", True),
    ("saved", "stale reason from an earlier attempt", False),
    ("blocked", "no bound target app", False),
    ("revise", "", False),
])
def test_repair_turn_leads_with_the_save_rejection_only_when_routed_back(outcome, feedback, leads):
    from factory_app.workflows.DesignDocs.tools.hook_save_feedback_directive import (
        inject_save_feedback_directive,
    )

    class Agent:
        name = "DesignDocsAgent"

        def __init__(self):
            self.context_variables = {"design_docs_save_outcome": outcome, "design_docs_save_feedback": feedback}
            self.system_message = "[ROLE]\nDesign the app."

        def update_system_message(self, message):
            self.system_message = message

    agent = Agent()
    inject_save_feedback_directive(agent, [])
    assert agent.system_message.startswith("[REPAIR REQUIRED]") is leads
    assert agent.system_message.endswith("[ROLE]\nDesign the app.")
    if leads:
        assert feedback in agent.system_message
        inject_save_feedback_directive(agent, [])
        assert agent.system_message.count("[REPAIR REQUIRED]") == 1
        # A later rejection replaces the earlier reason; the turn never acts on a stale one.
        agent.context_variables["design_docs_save_feedback"] = "omits canonical read grants ['get_tools']"
        inject_save_feedback_directive(agent, [])
        assert agent.system_message.count("[REPAIR REQUIRED]") == 1
        assert "['get_tools']" in agent.system_message and feedback not in agent.system_message
        assert agent.system_message.endswith("[ROLE]\nDesign the app.")


def test_owner_approval_persists_exact_policy_and_projects_from_summary(monkeypatch, persistence):
    context, summary = _approved_context(monkeypatch, persistence)
    policy = _bundle()["access_policy"]
    review = summary["access_policy_review"]
    assert review["status"] == "approved"
    assert review["reviewed_by"] == "owner"
    assert review["policy_sha256"] == access_policy_sha256(policy, summary["experience_spec"])
    assert review["build_id"] == "pricing_build"
    assert review["target_app_id"] == "reports-app"
    assert "Page /reports: no page-role gate; authentication and record ownership still apply." in (
        save_design_doc.use_ui_tool.await_args.args[1]["checkpoints"]
    )
    assert detach(context.get("access_policy")) == policy
    assert resolve_design_access_policy(context) == policy
    backend = next(call.kwargs for call in persistence[0].upsert_design_doc.await_args_list if call.kwargs["kind"] == "backend")
    assert backend["extra_fields"]["access_policy"] == policy
    assert backend["extra_fields"]["access_policy_review"] == review
    assert "## App role permissions" in backend["content"]
    assert "role_id: coordinator" in backend["content"]


@pytest.mark.parametrize("writes", [
    [],
    [{"operation": "create", "fields": ["status"]}, {"operation": "delete", "fields": []}],
])
def test_explicit_module_writes_require_review_and_bind_the_saved_contract(monkeypatch, persistence, writes):
    bundle = _bundle()
    bundle["access_policy"] = {"roles": [], "grants": []}
    bundle["surface_map"]["surfaces"][0]["owned_mutations"] = ["save_review"]
    collection = bundle["data_contract"]["surfaces"][0]["collections"][0]
    collection["fields"].append({**collection["fields"][0], "name": "summary", "required": False})
    collection["lifecycle"]["module_writes"] = writes
    models, _ = load_workflow_structured_outputs("DesignDocs")
    lifecycle = models["DataContractLifecycle"]
    assert lifecycle.model_validate(collection["lifecycle"]).model_dump(mode="json")["module_writes"] == writes
    assert lifecycle.model_validate({"write_mode": "module_action", "migration_policy": "additive_only"}).module_writes is None

    async def review(_tool, payload, **_kwargs):
        persistence[0].save_data_contract.assert_not_awaited()
        persistence[2].assert_not_awaited()
        points = payload["checkpoints"]
        if writes:
            assert "reports.reports allows create_report with client-editable fields status." in points
            assert "reports.reports allows delete_report with no client-editable fields." in points
        else:
            assert "reports.reports has no canonical module write actions." in points
        return {"action": "approve", "approved": True, "review_id": payload["review_id"]}

    ui = AsyncMock(side_effect=review)
    monkeypatch.setattr(save_design_doc, "use_ui_tool", ui)
    context = ownership._context(managed=False)
    result = inventory._save(context, bundle)
    assert result["outcome"] == "saved", result
    ui.assert_awaited_once()
    summary = persistence[2].await_args.kwargs["summary_payload"]
    data = persistence[0].save_data_contract.await_args.kwargs["data_contract"]
    assert data == summary["data_contract"]
    assert data["surfaces"][0]["collections"][0]["lifecycle"]["module_writes"] == writes
    assert summary["access_policy_review"]["status"] == "approved"
    context.set("design_docs_artifact", _record(summary))
    assert resolve_design_access_policy(context) == bundle["access_policy"]
    modified = deepcopy(summary)
    altered = modified["data_contract"]["surfaces"][0]["collections"][0]["lifecycle"]
    if writes:
        altered["module_writes"][0]["fields"].append("summary")
    else:
        del altered["module_writes"]
    context.set("design_docs_artifact", _record(modified))
    with pytest.raises(ValueError, match="review does not match"):
        resolve_design_access_policy(context)


def test_single_teammate_read_grant_requires_review_and_survives_design_materialization(monkeypatch, persistence):
    bundle = _bundle()
    bundle["access_policy"] = {"roles": [], "grants": []}
    collection = bundle["data_contract"]["surfaces"][0]["collections"][0]
    collection.update(tenancy="per_user", owner_field="author", read_grant="verified_teammate")
    collection["fields"].append({**collection["fields"][0], "name": "author"})
    models, _ = load_workflow_structured_outputs("DesignDocs")
    schema = models["DataContractCollection"]
    assert schema.model_validate(collection).model_dump(mode="json")["read_grant"] == "verified_teammate"
    private = {key: value for key, value in collection.items() if key != "read_grant"}
    assert schema.model_validate(private).read_grant is None
    with pytest.raises(ValueError):
        schema.model_validate({**collection, "read_grant": "public"})

    async def review(_tool, payload, **_kwargs):
        assert any("reports.reports" in line and "one verified teammate" in line for line in payload["checkpoints"])
        return {"action": "approve", "approved": True, "review_id": payload["review_id"]}

    monkeypatch.setattr(save_design_doc, "use_ui_tool", AsyncMock(side_effect=review))
    context = ownership._context(managed=False)
    result = inventory._save(context, bundle)
    assert result["outcome"] == "saved", result
    summary = persistence[2].await_args.kwargs["summary_payload"]
    saved = summary["data_contract"]["surfaces"][0]["collections"][0]
    assert saved["read_grant"] == "verified_teammate"
    context.set("design_docs_artifact", _record(summary))
    assert resolve_design_access_policy(context) == bundle["access_policy"]
    del saved["read_grant"]
    context.set("design_docs_artifact", _record(summary))
    with pytest.raises(ValueError, match="review does not match"):
        resolve_design_access_policy(context)


def test_disabled_canonical_mutation_rejected_before_review(monkeypatch, persistence):
    bundle = _bundle()
    collection = bundle["data_contract"]["surfaces"][0]["collections"][0]
    collection["lifecycle"]["module_writes"] = []
    bundle["surface_map"]["surfaces"][0]["owned_mutations"] = ["save_review", "update_report"]
    ui = AsyncMock()
    monkeypatch.setattr(save_design_doc, "use_ui_tool", ui)
    result = inventory._save(ownership._context(managed=False), bundle)
    assert result["outcome"] == "revise"
    assert "update_report" in result["error"] and "owned_mutations" in result["error"]
    assert "save_review" not in result["error"]
    ui.assert_not_awaited()
    persistence[2].assert_not_awaited()


def _read_bundle(read_actions):
    bundle = _bundle()
    bundle["surface_map"]["surfaces"][0]["custom_reads"] = ["summarize_reports"]
    collection = bundle["data_contract"]["surfaces"][0]["collections"][0]
    collection.update(tenancy="per_user", owner_field="user_id")
    collection["fields"].append({
        "name": "user_id", "type": "string", "required": True,
        "default": None, "enum": None, "nullable": False,
    })
    bundle["access_policy"]["grants"][0]["actions"].extend(read_actions)
    return bundle


@pytest.mark.parametrize("reads", [
    ["get_reports", "list_reports"],
    ["summarize_reports"],
    ["get_reports", "list_reports", "summarize_reports"],
])
@pytest.mark.parametrize("role_id,label", [("coordinator", "Coordinator"), ("member", "Member")])
def test_explicit_reads_are_reviewed_and_persisted_without_inferred_grants(
    monkeypatch, persistence, reads, role_id, label,
):
    from mozaiksai.core.workflow.generator_support.module_role_grants import compiled_role_grants

    bundle = _read_bundle(reads)
    policy = bundle["access_policy"]
    policy["roles"] = [{"role_id": role_id, "label": label, "description": "Verified role holders using their own reports."}]
    policy["grants"][0]["role_id"] = role_id
    actions = policy["grants"][0]["actions"]
    models, _ = load_workflow_structured_outputs("DesignDocs")
    assert models["DesignDocsBundle"].model_validate(bundle).access_policy.model_dump(mode="json") == policy
    ui = _approve(monkeypatch, persistence, actions=actions, label=label)
    context = ownership._context(managed=False)
    result = inventory._save(context, bundle)
    assert result["outcome"] == "saved", result
    payload = ui.await_args.args[1]
    assert "listed read and write actions" in payload["summary"]
    summary = persistence[2].await_args.kwargs["summary_payload"]
    assert summary["access_policy"] == policy
    assert summary["access_policy_review"]["policy_sha256"] == access_policy_sha256(policy, summary["experience_spec"])
    assert summary["access_policy_review"]["review_id"] == payload["review_id"]
    context.set("design_docs_artifact", _record(summary))
    assert resolve_design_access_policy(context) == policy
    assert compiled_role_grants(policy)[0]["id"] == role_id
    assert compiled_role_grants(policy)[0]["permissions"] == sorted(f"reports.{action}" for action in actions)


def test_adding_read_grants_requires_a_new_exact_policy_review(monkeypatch, persistence):
    context, original = _approved_context(monkeypatch, persistence)
    changed = deepcopy(original)
    changed["access_policy"]["grants"][0]["actions"].extend(["get_reports", "list_reports"])
    context.set("design_docs_artifact", _record(changed))
    with pytest.raises(ValueError, match="review does not match"):
        resolve_design_access_policy(context)

    for mock in persistence:
        mock.reset_mock()
    bundle = _read_bundle(["get_reports", "list_reports"])
    ui = _approve(monkeypatch, persistence, actions=bundle["access_policy"]["grants"][0]["actions"])
    assert inventory._save(ownership._context(managed=False), bundle)["outcome"] == "saved"
    reviewed = persistence[2].await_args.kwargs["summary_payload"]["access_policy_review"]
    assert reviewed["review_id"] == ui.await_args.args[1]["review_id"]
    assert reviewed["review_id"] != original["access_policy_review"]["review_id"]
    assert reviewed["policy_sha256"] != original["access_policy_review"]["policy_sha256"]
    assert reviewed["policy_sha256"] == access_policy_sha256(bundle["access_policy"], persistence[2].await_args.kwargs["summary_payload"]["experience_spec"])
    assert original["access_policy"] == _bundle()["access_policy"]


@pytest.mark.parametrize("reads", [["get_reports"], ["list_reports"], ["get_report", "list_reports"], ["search_reports"]])
def test_incomplete_or_undeclared_read_grants_fail_before_review(monkeypatch, persistence, reads):
    ui = AsyncMock()
    monkeypatch.setattr(save_design_doc, "use_ui_tool", ui)
    result = inventory._save(ownership._context(managed=False), _read_bundle(reads))
    assert result["outcome"] == "revise", result
    ui.assert_not_awaited()
    persistence[1].assert_not_called()
    persistence[2].assert_not_awaited()


@pytest.mark.parametrize("action,outcome", [("request_changes", "review_changes")])
def test_rejected_policy_never_becomes_an_artifact(monkeypatch, persistence, action, outcome):
    ui = _approve(monkeypatch, persistence, action=action)
    context = ownership._context(managed=False)
    result = inventory._save(context, _bundle())
    assert result["outcome"] == outcome, result
    ui.assert_awaited_once()
    persistence[1].assert_not_called()
    persistence[2].assert_not_awaited()
    assert context.get("access_policy") is None
    assert context.get("data_contract") is None


@pytest.mark.parametrize("prior_failures", [0, 1, 2])
def test_owner_corrections_preserve_structural_budget_and_still_require_fresh_approval(
    monkeypatch, persistence, prior_failures,
):
    context = ownership._context(managed=False)
    ui = _approve(monkeypatch, persistence, action="request_changes")
    invalid = _bundle()
    invalid["access_policy"]["grants"][0]["actions"] = ["create_report"]
    for attempt in range(prior_failures):
        assert inventory._save(context, invalid)["outcome"] == "revise"
        assert context.get("design_docs_save_attempts") == attempt + 1
    ui.assert_not_awaited()

    for _ in range(2):
        assert inventory._save(context, _bundle())["outcome"] == "review_changes"
        assert context.get("design_docs_save_attempts") == prior_failures
        assert context.get("access_policy") is None
    assert len({call.args[1]["review_id"] for call in ui.await_args_list}) == 2
    persistence[1].assert_not_called()
    persistence[2].assert_not_awaited()

    _approve(monkeypatch, persistence)
    revised = _bundle()
    revised["access_policy"]["roles"][0]["description"] = "Only the designated report coordinators."
    assert inventory._save(context, revised)["outcome"] == "saved"
    assert context.get("design_docs_save_attempts") == prior_failures + 1
    summary = persistence[2].await_args.kwargs["summary_payload"]
    assert summary["access_policy_review"]["policy_sha256"] == access_policy_sha256(revised["access_policy"], summary["experience_spec"])
    assert summary["access_policy_review"]["status"] == "approved"


def test_owner_correction_does_not_allow_an_extra_structural_failure(monkeypatch, persistence):
    context = ownership._context(managed=False)
    ui = _approve(monkeypatch, persistence, action="request_changes")
    invalid = _bundle()
    invalid["access_policy"]["grants"][0]["actions"] = ["create_report"]
    for _ in range(2):
        assert inventory._save(context, invalid)["outcome"] == "revise"
    assert inventory._save(context, _bundle())["outcome"] == "review_changes"
    assert context.get("design_docs_save_attempts") == 2

    rejected = inventory._save(context, invalid)
    assert rejected["outcome"] == "blocked"
    assert rejected["outcome_error"] == "attempts_exhausted"
    assert "omits canonical write grants" in rejected["error"]
    assert context.get("design_docs_save_attempts") == 3
    assert inventory._save(context, _bundle())["outcome_error"] == "attempts_exhausted"
    ui.assert_awaited_once()
    persistence[1].assert_not_called()
    persistence[2].assert_not_awaited()


def test_owner_request_and_correction_reach_the_next_model_call_after_a_structural_rejection(monkeypatch, persistence):
    import json

    from ag2 import Agent

    from mozaiksai.core.workflow.execution.middleware import build_statusbar_middleware
    from tests.test_statusbar_middleware import _Provider

    context = ownership._context(managed=False)
    request = "Let me share my report with one teammate."
    correction = "Let me edit my own report and remove the teammate's access."
    context.set("refinement_request", request)
    _approve(monkeypatch, persistence, action="request_changes", overrides={"rationale": correction})
    assert inventory._save(context, _bundle())["outcome"] == "review_changes"
    invalid = _bundle()
    invalid["access_policy"]["grants"][0]["actions"] = ["create_report"]
    rejected = inventory._save(context, invalid)
    assert rejected["outcome"] == "revise"
    assert context.get("design_docs_owner_feedback") == correction

    config = yaml.safe_load((inventory.ROOT / "factory_app/workflows/DesignDocs/middleware.yaml").read_text(encoding="utf-8"))
    variables = next(entry["variables"] for entry in config["statusbar_middleware"] if entry["agent"] == "DesignDocsAgent")
    provider = _Provider()
    agent = Agent("DesignDocsAgent", prompt="Propose a revised design.", config=provider, middleware=[
        build_statusbar_middleware(context_bridge=context, variables=variables),
    ])
    asyncio.run(agent.ask("Continue."))
    last_input = json.dumps(provider.calls[0]["messages"][-1])
    for item in (request, correction, "omits canonical write grants"):
        assert item in last_input
    assert context.get("access_policy") is None
    _approve(monkeypatch, persistence)
    assert inventory._save(context, _bundle())["outcome"] == "saved"
    assert context.get("design_docs_owner_feedback") == ""


@pytest.mark.parametrize("overrides", [{"review_id": "old-review"}, {"approved": True}, {"approved": "false"}])
def test_invalid_owner_correction_never_refunds_attempt(monkeypatch, persistence, overrides):
    context = ownership._context(managed=False)
    _approve(monkeypatch, persistence, action="request_changes", overrides=overrides)
    assert inventory._save(context, _bundle())["outcome"] == "blocked"
    assert context.get("design_docs_save_attempts") == 1
    assert inventory._save(context, _bundle())["outcome_error"] == "retry_not_permitted"
    persistence[1].assert_not_called()
    persistence[2].assert_not_awaited()


def test_builtin_cancel_is_the_only_cancel_control_and_never_persists(monkeypatch, persistence):
    ui = AsyncMock(return_value={"status": "cancelled", "action": "cancel"})
    monkeypatch.setattr(save_design_doc, "use_ui_tool", ui)
    result = inventory._save(ownership._context(managed=False), _bundle())
    assert result["outcome"] == "blocked", result
    assert [action["id"] for action in ui.await_args.args[1]["actions"]] == ["approve", "request_changes"]
    persistence[1].assert_not_called()
    persistence[2].assert_not_awaited()


@pytest.mark.parametrize("overrides", [{"review_id": "old-draft"}, {"approved": False}, {"approved": "true"}])
def test_stale_or_malformed_review_fails_closed(monkeypatch, persistence, overrides):
    _approve(monkeypatch, persistence, overrides=overrides)
    result = inventory._save(ownership._context(managed=False), _bundle())
    assert result["outcome"] == "blocked", result
    persistence[1].assert_not_called()


@pytest.mark.parametrize("workflow_requested", [False, True])
def test_empty_policy_needs_no_review(monkeypatch, persistence, workflow_requested):
    ui = AsyncMock(side_effect=AssertionError("No grants need review"))
    monkeypatch.setattr(save_design_doc, "use_ui_tool", ui)
    context = ownership._context(managed=False)
    if workflow_requested:
        context.set("build_mode", "revision")
        context.set("change_intent", {"requires_workflow_revision": True})
    result = inventory._save(context, inventory._bundle(pricing=False))
    assert result["outcome"] == "saved", result
    ui.assert_not_awaited()
    summary = persistence[2].await_args.kwargs["summary_payload"]
    assert summary["access_policy"] == {"roles": [], "grants": []}
    assert summary["access_policy_review"]["status"] == "not_required"
    context.set("design_docs_artifact", _record(summary))
    assert resolve_design_access_policy(context) == {"roles": [], "grants": []}


@pytest.mark.parametrize("context_key,context_value", [
    ("change_intent", {"requires_workflow_revision": True}),
    ("impact_set", {"affected_declarative_families": ["workflow_bundle", "app_bundle"]}),
])
def test_workflow_revision_shows_missing_surface_on_existing_review(monkeypatch, persistence, context_key, context_value):
    context = ownership._context(managed=False)
    context.set("build_mode", "revision")
    context.set(context_key, context_value)
    bundle = _bundle()
    bundle["surface_map"]["surfaces"][0]["events_emitted"] = ["domain.reports.created"]
    ui = _approve(monkeypatch, persistence, action="request_changes")
    assert inventory._save(context, bundle)["outcome"] == "review_changes"
    card = ui.await_args.args[1]
    assert "This design declares no workflow surfaces." in card["checkpoints"]
    assert "Module reports. Emitted events include domain.reports.created." in card["checkpoints"]
    assert [button["id"] for button in card["actions"]] == ["approve", "request_changes"]
    persistence[2].assert_not_awaited()


@pytest.mark.parametrize("triggers,workflow_line", [
    (["summarize-report"], "Declared workflow triggers include summarize-report."),
    ([], "No workflow triggers are declared."),
])
def test_design_review_shows_typed_workflow_surfaces_and_source_declarations(monkeypatch, persistence, triggers, workflow_line):
    context = ownership._context(managed=False)
    context.set("concept_blueprint", {
        **context.get("concept_blueprint"), "agentic_capabilities": ["Generate report summaries."],
    })
    bundle = _bundle()
    reports, = bundle["surface_map"]["surfaces"]
    reports["events_emitted"] = ["domain.reports.created", "domain.reports.edited"]
    reports["workflow_triggers"] = ["summarize-report"]
    bundle["surface_map"]["surfaces"].append({
        "surface_id": "report_summary", "label": "Report summary", "surface_kind": "workflow",
        "owner": "app", "workflow_triggers": triggers,
    })
    ui = _approve(monkeypatch, persistence)
    result = inventory._save(context, bundle)
    assert result["outcome"] == "saved", result
    card = ui.await_args.args[1]
    assert "Workflow Report summary (report_summary). " + workflow_line in card["checkpoints"]
    assert (
        "Module reports. Emitted events include domain.reports.created, domain.reports.edited. "
        "Declared workflow triggers include summarize-report."
    ) in card["checkpoints"]
    summary = persistence[2].await_args.kwargs["summary_payload"]
    assert summary["access_policy_review"]["policy_sha256"] == access_policy_sha256(bundle["access_policy"], summary["experience_spec"])


@pytest.mark.parametrize("field,value,error", [
    ("role_id", "unknown", "unknown role"),
    ("collection", "missing", "unknown app-owned collection"),
    ("actions", ["create_report"], "omits canonical write"),
    ("actions", ["grant_admin"], "not an approved action"),
])
def test_invalid_policy_is_repaired_before_review(monkeypatch, persistence, field, value, error):
    ui = AsyncMock()
    monkeypatch.setattr(save_design_doc, "use_ui_tool", ui)
    bundle = _bundle()
    bundle["access_policy"]["grants"][0][field] = value
    result = inventory._save(ownership._context(managed=False), bundle)
    assert result["outcome"] == "revise", result
    assert error in result["error"]
    ui.assert_not_awaited()
    persistence[1].assert_not_called()


def test_current_lifecycle_alone_does_not_approve_grants(monkeypatch, persistence):
    context, summary = _approved_context(monkeypatch, persistence)
    summary.pop("access_policy_review")
    context.set("design_docs_artifact", _record(summary))
    with pytest.raises(ValueError, match="review does not match"):
        resolve_design_access_policy(context)


def test_review_digest_cannot_approve_changed_policy(monkeypatch, persistence):
    context, summary = _approved_context(monkeypatch, persistence)
    summary["access_policy"]["roles"][0]["description"] = "Changed unreviewed authority"
    context.set("design_docs_artifact", _record(summary))
    with pytest.raises(ValueError, match="review does not match"):
        resolve_design_access_policy(context)


def test_refinement_draft_is_only_usable_by_its_bound_build(monkeypatch, persistence):
    context, summary = _approved_context(monkeypatch, persistence)
    record = {**_record(summary), "lifecycle_status": "draft"}
    context.set("design_docs_build_artifact", record)
    assert resolve_design_access_policy(context) == summary["access_policy"]
    record["commit_metadata"]["metadata"]["summary_payload"]["access_policy_review"]["build_id"] = "another-build"
    context.set("design_docs_build_artifact", record)
    with pytest.raises(ValueError, match="different build"):
        resolve_design_access_policy(context)


def test_review_from_another_app_cannot_grant_permissions(monkeypatch, persistence):
    context, summary = _approved_context(monkeypatch, persistence)
    context.set("design_docs_artifact", {**_record(summary), "app_id": "other-app"})
    with pytest.raises(ValueError, match="this app's DesignDocs"):
        resolve_design_access_policy(context)


def test_review_cannot_be_rebound_to_changed_collection_ownership(monkeypatch, persistence):
    context, _ = _approved_context(monkeypatch, persistence)
    contract = detach(context.get("data_contract"))
    contract["surfaces"][0]["collections"][0]["ownership"]["surface_id"] = "other_module"
    context.set("data_contract", contract)
    with pytest.raises(ValueError, match="does not match data_contract"):
        resolve_design_access_policy(context)


def test_candidate_state_cannot_self_grant():
    assert resolve_design_access_policy(None) is None
    assert resolve_design_access_policy({}) is None
    with pytest.raises(ValueError, match="no reviewed DesignDocs artifact"):
        resolve_design_access_policy({"access_policy": _bundle()["access_policy"]})


def test_agent_workers_load_the_same_review_as_app_workers(monkeypatch, persistence):
    from mozaiksai.core.workflow.context.variables import _materialize_query_template
    from mozaiksai.core.workflow.generator_support.module_action_inventory import (
        pack_owned_output_paths,
    )

    context, summary = _approved_context(monkeypatch, persistence)
    definitions = {}
    for workflow in ("AgentGenerator", "AppGenerator"):
        path = inventory.ROOT / "factory_app/workflows" / workflow / "context_variables.yaml"
        definitions[workflow] = yaml.safe_load(path.read_text(encoding="utf-8"))["definitions"]
    for key in ("design_docs_artifact", "design_docs_build_artifact"):
        source = definitions["AgentGenerator"][key]
        assert source == definitions["AppGenerator"][key]
        assert source["authorization"] and not source["model_visible"]
        query = _materialize_query_template(source["source"]["query_template"], context, "studio")
        assert query["app_id"] == "reports-app"
        assert "commit_metadata" in source["source"]["fields"]
        if key == "design_docs_build_artifact":
            assert query["commit_metadata.metadata.summary_payload.access_policy_review.build_id"] == (
                summary["access_policy_review"]["build_id"]
            )
    context.set("design_docs_build_artifact", _record(deepcopy(summary)))
    context.set("workflow_name", "AgentGenerator")
    assert not pack_owned_output_paths(context)
    summary["access_policy_review"]["status"] = "blocked"
    context.set("design_docs_build_artifact", _record(summary))
    with pytest.raises(ValueError, match="explicit owner approval"):
        pack_owned_output_paths(context)


def test_only_runtime_can_load_review_artifacts_and_lifecycle_can_project_grants():
    definitions = yaml.safe_load((inventory.ROOT / "factory_app/workflows/AppGenerator/context_variables.yaml").read_text(encoding="utf-8"))["definitions"]
    policy = build_context_authority_policy(
        workflow_name="AppGenerator", definitions={key: definitions[key] for key in (
            "design_docs_artifact", "design_docs_build_artifact", "access_policy",
        )},
    )
    for key in ("design_docs_artifact", "design_docs_build_artifact"):
        assert policy.can_write(key, writer_id="runtime_system")
        for writer in ("caller_input", "agent_text", "context_bridge", "structured_output", "persisted_replay", "deterministic_tool"):
            assert not policy.can_write(key, writer_id=writer), (key, writer)
    assert policy.can_write("access_policy", writer_id="lifecycle_tool")
    assert not policy.can_write("access_policy", writer_id="context_bridge")
    assert not policy.can_write("access_policy", writer_id="persisted_replay")


def test_shared_role_projection_exposes_only_resolved_code_derived_permissions(monkeypatch, persistence):
    from factory_app.workflows._shared.design_access_policy import inject_design_access_policy
    from mozaiksai.core.workflow.generator_support.module_role_grants import compiled_role_grants

    context, summary = _approved_context(monkeypatch, persistence)
    before = detach(context.get("design_docs_artifact"))
    agent = SimpleNamespace(name="ConfigMiddlewareAgent", context_variables=context, _system_message="Original")
    inject_design_access_policy(agent, [])
    marker = "Code-derived authorization.roles (reference only; do not edit grants):\n"
    assert json.loads(agent._system_message.split(marker, 1)[1]) == compiled_role_grants(summary["access_policy"])
    assert "reports.update_report" in agent._system_message
    assert detach(context.get("design_docs_artifact")) == before
    original = agent._system_message
    inject_design_access_policy(agent, [])
    assert agent._system_message == original
    context.set("design_docs_artifact", None)
    with pytest.raises(ValueError, match="no reviewed DesignDocs artifact"):
        inject_design_access_policy(agent, [])
    assert agent._system_message == original


@pytest.mark.parametrize("operation", ["get", "list"])
def test_native_protected_read_closure_and_fixture_reuse_existing_approved_role(operation):
    from mozaiksai.core.workflow.generator_support.code_files import (
        extract_code_file_map_from_payload,
    )
    from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import (
        load_module_smoke_fixtures,
    )
    from mozaiksai.core.workflow.generator_support.module_write_actions import close_module_actions
    from tests.test_app_runtime_role_smoke import _role_bundle
    from tests.test_generated_role_grants import _arguments, _closed

    payload = _closed()
    action_id = f"{operation}_tasks"
    action = next(item for item in payload["module_contract"]["module_yaml"]["actions"] if item["id"] == action_id)
    assert action["permissions"] == []
    permission = "tasks.update_task"
    action["permissions"] = [permission]
    if operation == "get":
        action["input_schema"] = {"type": "object", "properties": {"lookup": {"type": "string"}},
                                  "required": ["lookup"], "additionalProperties": False}
    params = [{"field": "lookup", "source": "record", "record_field": "task_id"}] if operation == "get" else []
    fixture = {"action": action_id, "roles": ["coordinator"], "setup": [], "params": params}
    payload["module_contract"]["fixtures_yaml"] = {"schema_version": "mozaiks.module_smoke_fixtures.v1", "fixtures": [fixture]}
    before = deepcopy(payload)
    closed = close_module_actions(payload, **_arguments())
    assert payload == before
    actual = next(item for item in closed["module_contract"]["module_yaml"]["actions"] if item["id"] == action_id)
    assert actual["permissions"] == [permission] and actual["input_schema"] == action["input_schema"]
    files = _role_bundle("app_wide")
    auth_before = files["config/auth.yaml"]
    files.update(extract_code_file_map_from_payload(closed))
    files["data/contract.json"] = json.dumps(_arguments()["data_contract"])
    admitted = load_module_smoke_fixtures(files)
    assert admitted["task_management", action_id].roles == ["coordinator"]
    assert files["config/auth.yaml"] == auth_before
    manifest_path = "modules/task_management/module.yaml"
    manifest = yaml.safe_load(files[manifest_path])
    next(item for item in manifest["actions"] if item["id"] == action_id)["permissions"] = []
    files[manifest_path] = yaml.safe_dump(manifest)
    with pytest.raises(ValueError, match="unrelated or redundant"):
        load_module_smoke_fixtures(files)
