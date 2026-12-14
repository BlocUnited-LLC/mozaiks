from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from mozaiksai.core.session.build_context import (
    BuildContextError,
    load_build_context,
    merge_build_context,
    read_build_context_yaml,
    reuse_build_context_parses,
)
from mozaiksai.core.session.launcher import apply_launch_context_provider
from mozaiksai.core.workflow.context.projection import inject_build_context_projections


def _write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def test_yaml_reuse_is_bounded_and_does_not_remember_failures(tmp_path):
    path = tmp_path / "context.yaml"
    with patch.object(yaml, "safe_load", wraps=yaml.safe_load) as parse, reuse_build_context_parses():
        for i in range(33):
            path.write_text(f"id: {i}", encoding="utf-8")
            assert read_build_context_yaml(path) == {"id": i}
        assert read_build_context_yaml(path) == {"id": 32}
        assert parse.call_count == 33
        path.write_text("id: 0", encoding="utf-8")
        assert read_build_context_yaml(path) == {"id": 0}
        assert parse.call_count == 34

        path.write_text("x" * 16_385, encoding="utf-8")
        for _ in range(2):
            assert len(read_build_context_yaml(path)) == 16_385
        assert parse.call_count == 36

        path.write_text("broken: [", encoding="utf-8")
        for _ in range(2):
            with pytest.raises(yaml.YAMLError):
                read_build_context_yaml(path)
        assert parse.call_count == 38


def test_parse_reuse_preserves_deep_yaml_aliases_without_sharing_mutations(tmp_path):
    path = tmp_path / "context.yaml"
    path.write_text(
        "root: null\na0: &a0 []\n"
        + "".join(f"a{i}: &a{i} [*a{i - 1}]\n" for i in range(1, 600))
        + "root: *a599\n",
        encoding="utf-8",
    )
    with reuse_build_context_parses():
        first = read_build_context_yaml(path)
        first["root"].clear()
        assert first["a599"] == []
        second = read_build_context_yaml(path)
        assert second["root"][0] is second["a598"]


def _build_context_root(tmp_path: Path) -> Path:
    root = tmp_path / "build_context"
    context_root = root / "AcmeEnterprise"
    _write_yaml(
        context_root / "context.yaml",
            {
                "context_id": "acme_operator",
                "applies_to_workflows": ["AppGenerator"],
                "assets": [
                    {"path": "contract.yaml", "kind": "contract"},
                ],
                "values": {
                    "operator_capabilities": ["enterprise_sso", "audit_export"],
                    "provider_backed_capabilities": [{"capability_id": "sso.login"}],
                    "capability_registry": {
                        "sso": {
                            "capability_pack_id": "enterprise_sso",
                            "implementation_mode": "external_integration",
                        }
                    },
                },
                "pack": {
                    "id": "enterprise_sso",
                    "version": "0.1.0",
                    "display_name": "Enterprise SSO",
                    "description": "SAML/OIDC login and group sync.",
                    "status": "active",
                },
                "capabilities": [{"capability_id": "sso.login"}],
                "projections": {
                    "context_variables": {
                        "operator_capabilities": {"from": "operator_capabilities"},
                        "capability_packs": {"from": "capability_packs"},
                        "operator_contracts": {"from": "operator_contracts"},
                        "capability_registry": {"from": "capability_registry"},
                        "provider_backed_capabilities": {
                            "from": "provider_backed_capabilities",
                        },
                    },
                },
            },
    )
    _write_yaml(
        context_root / "contract.yaml",
        {
            "contract_id": "enterprise_sso",
            "instructions": ["Generate only app-owned SSO facade code."],
        },
    )
    return root


def test_build_context_projects_only_declared_workflow_values(tmp_path: Path) -> None:
    root = _build_context_root(tmp_path)

    context = merge_build_context(
        build_context_root=root,
        workflow_id="AppGenerator",
        context_variables={"screen": "studio-create"},
        trigger_payload={
            "builder_options": {
                "provider_backed_capabilities": [{"capability_id": "sso.login"}]
            }
        },
    )

    assert context["screen"] == "studio-create"
    assert context["operator_capabilities"] == ["enterprise_sso", "audit_export"]
    assert context["capability_registry"]["sso"]["capability_pack_id"] == "enterprise_sso"
    assert context["capability_packs"][0]["id"] == "enterprise_sso"
    assert context["capability_packs"][0]["capability_source"] == "operator_pack"
    assert context["capability_packs"][0]["pack_source_path"] == str((root / "AcmeEnterprise").resolve())
    assert "context_id" not in context["capability_packs"][0]
    assert "assets" not in context["capability_packs"][0]
    assert context["operator_contracts"][0]["contract_id"] == "enterprise_sso"
    assert context["provider_backed_capabilities"] == [{"capability_id": "sso.login"}]
    assert "packs" not in context


def test_build_context_does_not_project_to_unmapped_workflow(tmp_path: Path) -> None:
    root = _build_context_root(tmp_path)

    context = merge_build_context(
        build_context_root=root,
        workflow_id="AgentGenerator",
        context_variables={},
    )

    assert context == {}


def test_launch_and_resume_read_each_registry_once_and_observe_changes(tmp_path: Path) -> None:
    from mozaiksai.core.data.persistence.persistence_manager import (
        _context_authority_policy_for_workflow,
    )
    from mozaiksai.core.session.build_context import load_trusted_build_context

    root = _build_context_root(tmp_path)
    path = root / "AcmeEnterprise" / "context.yaml"
    policy = _context_authority_policy_for_workflow("AppGenerator")
    with patch("mozaiksai.core.session.build_context.load_build_context", wraps=load_build_context) as load:
        initial = merge_build_context(build_context_root=root, workflow_id="AppGenerator")
        paths = [call.args[0] for call in load.call_args_list]
        assert path in paths and len(paths) == len(set(paths))

        config = load_build_context(path)
        config["values"]["operator_capabilities"] = ["enterprise_sso"]
        _write_yaml(path, config)
        load.reset_mock()
        resumed = load_trusted_build_context(policy, build_context_root=root)
        paths = [call.args[0] for call in load.call_args_list]
        assert path in paths and len(paths) == len(set(paths))
        assert resumed["operator_capabilities"] == ["enterprise_sso"]

        with pytest.raises(BuildContextError, match="operator_capabilities"):
            merge_build_context(build_context_root=root, workflow_id="AppGenerator", context_variables=initial)

        path.unlink()
        assert load_trusted_build_context(policy, build_context_root=root) == {}


def test_launch_isolates_protected_aliases_too_deep_to_copy(tmp_path: Path) -> None:
    path = tmp_path / "registry" / "context.yaml"
    path.parent.mkdir()
    path.write_text(
        "context_id: registry\napplies_to_workflows: [AppGenerator]\nassets: []\n"
        "values:\n  a0: &a0 []\n"
        + "".join(f"  a{i}: &a{i} [*a{i - 1}]\n" for i in range(1, 600))
        + "projections:\n  context_variables:\n"
        "    provider_backed_capabilities: a599\n"
        "    carry_forward_modules: a599\n",
        encoding="utf-8",
    )
    context = merge_build_context(build_context_root=tmp_path, workflow_id="AppGenerator")
    context["carry_forward_modules"][0].clear()
    assert context["provider_backed_capabilities"][0]
    with pytest.raises(BuildContextError, match="Untrusted override"):
        merge_build_context(
            build_context_root=tmp_path, workflow_id="AppGenerator",
            context_variables={"provider_backed_capabilities": []},
        )


def test_writable_projection_cannot_mutate_protected_registry_values(tmp_path: Path) -> None:
    root = _build_context_root(tmp_path)
    path = root / "AcmeEnterprise" / "context.yaml"
    config = load_build_context(path)
    config["projections"]["context_variables"]["carry_forward_modules"] = {"from": "operator_capabilities"}
    _write_yaml(path, config)

    context = merge_build_context(build_context_root=root, workflow_id="AppGenerator")
    context["carry_forward_modules"].clear()
    assert context["operator_capabilities"] == ["enterprise_sso", "audit_export"]


def test_existing_context_cannot_override_trusted_build_context(tmp_path: Path) -> None:
    root = _build_context_root(tmp_path)

    with pytest.raises(BuildContextError, match="operator_capabilities"):
        merge_build_context(
            build_context_root=root,
            workflow_id="AppGenerator",
            context_variables={"operator_capabilities": ["already_set"]},
        )


def test_shipped_root_does_not_project_unselected_packs_into_agentgenerator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = Path(__file__).resolve().parents[1] / "factory_app"
    monkeypatch.setenv("MOZAIKS_FACTORY_APP_PATH", str(factory))
    context = merge_build_context(workflow_id="AgentGenerator", build_context_root=factory / "build_context")
    assert not context.get("capability_packs")


def test_merge_build_context_rejects_missing_explicit_root(tmp_path: Path) -> None:
    with pytest.raises(BuildContextError, match="existing directory"):
        merge_build_context(
            build_context_root=tmp_path / "missing_build_context", workflow_id="AppGenerator",
        )


def test_merge_build_context_noop_when_workspace_has_no_build_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOZAIKS_BUILD_CONTEXT_PATH", raising=False)
    context = merge_build_context(
        workspace_path=tmp_path,
        workflow_id="AppGenerator",
        context_variables={"screen": "studio-create"},
    )
    assert context == {"screen": "studio-create"}


@pytest.mark.asyncio
async def test_launch_context_provider_must_return_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "invalid_launch_provider", SimpleNamespace(provide=lambda **kwargs: []))
    monkeypatch.setenv("MOZAIKS_LAUNCH_CONTEXT_PROVIDER", "invalid_launch_provider:provide")
    with pytest.raises(TypeError, match="must return a mapping"):
        await apply_launch_context_provider(
            workflow_id="AppGenerator", context_variables={}, app_id="app", user_id="user", trigger_source="chat",
        )


def test_merge_build_context_noop_when_no_context_path_provided(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOZAIKS_BUILD_CONTEXT_PATH", raising=False)
    monkeypatch.delenv("MOZAIKS_APP_WORKSPACE_PATH", raising=False)

    context = merge_build_context(
        workflow_id="AppGenerator",
        context_variables={"screen": "studio-create"},
    )
    assert context == {"screen": "studio-create"}


def test_load_build_context_rejects_missing_context_id(tmp_path: Path) -> None:
    context_file = tmp_path / "build_context" / "AcmeEnterprise" / "context.yaml"
    context_file.parent.mkdir(parents=True)
    context_file.write_text("operator_capabilities: [x]\n", encoding="utf-8")

    with pytest.raises(BuildContextError, match="context_id"):
        load_build_context(context_file)


def test_load_build_context_rejects_unknown_root_key(tmp_path: Path) -> None:
    context_file = tmp_path / "build_context" / "AcmeEnterprise" / "context.yaml"
    _write_yaml(
        context_file,
        {
            "context_id": "acme_operator",
            "applies_to_workflows": ["AppGenerator"],
            "assets": [],
            "secret_override": "do not project",
        },
    )

    with pytest.raises(BuildContextError, match="secret_override"):
        load_build_context(context_file)


def test_load_build_context_rejects_unknown_pack_key(tmp_path: Path) -> None:
    context_file = tmp_path / "build_context" / "AcmeEnterprise" / "context.yaml"
    _write_yaml(
        context_file,
        {
            "context_id": "acme_operator",
            "applies_to_workflows": ["AppGenerator"],
            "assets": [],
            "pack": {
                "id": "acme_operator",
                "version": "0.1.0",
                "hidden_injection": "do not project",
            },
        },
    )

    with pytest.raises(BuildContextError, match="pack.hidden_injection"):
        load_build_context(context_file)


def test_unknown_asset_kind_rejected_before_workflow_projection(tmp_path: Path) -> None:
    root = tmp_path / "build_context"
    context_file = root / "AcmeEnterprise" / "context.yaml"
    _write_yaml(
        context_file,
        {
            "context_id": "acme_operator",
            "applies_to_workflows": ["AppGenerator"],
            "assets": [{"path": "unknown.yaml", "kind": "agent_payload"}],
            "projections": {
                "context_variables": {
                    "operator_payload": {"value": "must not project"},
                },
            },
        },
    )

    with pytest.raises(BuildContextError, match="asset.kind"):
        merge_build_context(build_context_root=root, workflow_id="AppGenerator", context_variables={})


def test_malformed_assets_do_not_reach_agent_projection(tmp_path: Path) -> None:
    root = tmp_path / "build_context"
    context_root = root / "AcmeEnterprise"
    _write_yaml(
        context_root / "context.yaml",
        {
            "context_id": "acme_operator",
            "applies_to_workflows": ["AppGenerator"],
            "assets": [{"path": "catalog.yaml", "kind": "catalog", "unexpected": True}],
        },
    )
    _write_yaml(context_root / "catalog.yaml", {"items": [{"id": "should_not_render"}]})

    class _Agent:
        name = "AppPlanAgent"
        _system_message = "base prompt"
        context_variables = {"build_context_root": str(root)}

    agent = _Agent()
    with pytest.raises(BuildContextError, match="unexpected"):
        inject_build_context_projections(agent, [])

    assert agent._system_message == "base prompt"


def test_load_build_context_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(BuildContextError, match="not found"):
        load_build_context(tmp_path / "build_context" / "AcmeEnterprise" / "context.yaml")


def test_inactive_pack_is_not_projected(tmp_path: Path) -> None:
    root = tmp_path / "build_context"
    context_root = root / "Payments"
    _write_yaml(
        context_root / "context.yaml",
        {
            "context_id": "operator",
            "applies_to_workflows": ["AppGenerator"],
            "assets": [],
            "pack": {"id": "mozaikspay", "version": "0.1.0", "status": "inactive"},
            "projections": {
                "context_variables": {"capability_packs": {"from": "capability_packs"}},
            },
        },
    )

    context = merge_build_context(build_context_root=root, workflow_id="AppGenerator", context_variables={})
    assert context["capability_packs"] == []


@pytest.mark.asyncio
async def test_launch_context_provider_reads_build_context_via_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = _build_context_root(tmp_path)
    monkeypatch.setenv("MOZAIKS_BUILD_CONTEXT_PATH", str(root))
    monkeypatch.setenv(
        "MOZAIKS_LAUNCH_CONTEXT_PROVIDER",
        "mozaiksai.core.session.build_context:merge_build_context",
    )

    context = await apply_launch_context_provider(
        workflow_id="AppGenerator",
        requested_workflow_id="AppGenerator",
        context_variables={"screen": "studio-create"},
        trigger_payload={},
        app_id="app_123",
        user_id="user_123",
        trigger_source="chat",
    )

    assert context["screen"] == "studio-create"
    assert context["operator_capabilities"] == ["enterprise_sso", "audit_export"]


@pytest.mark.asyncio
async def test_invalid_launch_context_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _build_context_root(tmp_path)
    _write_yaml(root / "AcmeEnterprise" / "context.yaml", {"context_id": "invalid", "unexpected": True})
    monkeypatch.setenv("MOZAIKS_BUILD_CONTEXT_PATH", str(root))
    monkeypatch.setenv("MOZAIKS_LAUNCH_CONTEXT_PROVIDER", "mozaiksai.core.session.build_context:merge_build_context")

    with pytest.raises(BuildContextError, match="unexpected"):
        await apply_launch_context_provider(
            workflow_id="AppGenerator", context_variables={}, app_id="app", user_id="user", trigger_source="chat",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["missing_separator", ":function", "module:"])
async def test_invalid_launch_context_provider_spec_is_rejected(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    monkeypatch.setenv("MOZAIKS_LAUNCH_CONTEXT_PROVIDER", provider)
    with pytest.raises(ValueError, match="module:function"):
        await apply_launch_context_provider(
            workflow_id="AppGenerator", context_variables={}, app_id="app", user_id="user", trigger_source="chat",
        )


def test_packaged_catalog_and_workspace_catalog_compose_outside_checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    context_root = workspace / "build_context" / "AppGenerator"
    _write_yaml(context_root / "context.yaml", {
        "context_id": "operator_catalog", "applies_to_workflows": ["AppGenerator"],
        "assets": [{"path": "catalog.yaml", "kind": "catalog", "projections": [{
            "id": "operator_catalog", "records": "capabilities", "recipients": ["AppPlanAgent"],
            "render": "summary", "marker": "CAPABILITY_DIRECTORY_CONTEXT", "heading": "Operator Catalog",
        }]}],
    })
    _write_yaml(context_root / "catalog.yaml", {"capabilities": [{"id": "operator_example", "label": "Operator Example"}]})
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MOZAIKS_BUILD_CONTEXT_PATH", raising=False)
    monkeypatch.setenv("MOZAIKS_APP_WORKSPACE_PATH", str(workspace))

    class Agent:
        name = "AppPlanAgent"
        _system_message = "Choose capabilities: {{CAPABILITY_DIRECTORY_CONTEXT}}"

    agent = Agent()
    inject_build_context_projections(agent, [])
    assert "CAPABILITY DIRECTORY" in agent._system_message
    assert "mozaikspay" in agent._system_message
    assert "Operator Example" in agent._system_message
    assert "{{CAPABILITY_DIRECTORY_CONTEXT}}" not in agent._system_message


def test_factory_workflow_catalog_yamls_exist() -> None:
    """All factory prompt catalog YAMLs must live under factory_app/build_context."""

    factory_build_context = Path(__file__).resolve().parents[1] / "factory_app" / "build_context"

    expected = {
        factory_build_context / "AppGenerator" / "domain_catalogs.yaml",
        factory_build_context / "AppGenerator" / "capability_routing.yaml",
        factory_build_context / "AppGenerator" / "file_contracts.yaml",
        factory_build_context / "AppGenerator" / "module_archetypes.yaml",
        factory_build_context / "AppGenerator" / "shell_presets.yaml",
        factory_build_context / "AppGenerator" / "workflow_archetypes.yaml",
        factory_build_context / "AgentGenerator" / "ag2_network_patterns.yaml",
    }
    for path in expected:
        assert path.exists(), f"Missing factory workflow catalog: {path}"


def test_all_first_party_build_contexts_load() -> None:
    factory_build_context = Path(__file__).resolve().parents[1] / "factory_app" / "build_context"

    for context_path in sorted(factory_build_context.glob("*/context.yaml")):
        loaded = load_build_context(context_path)
        assert loaded["context_id"]


def test_load_and_materialization_accept_same_representative_pack(tmp_path: Path) -> None:
    from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
        resolve_templates_for_pack,
    )

    pack_root = tmp_path / "build_context" / "valid_pack"
    _write_yaml(
        pack_root / "context.yaml",
        {
            "context_id": "valid_pack",
            "applies_to_workflows": ["AppGenerator"],
            "assets": [{"path": "templates", "kind": "templates"}],
            "pack": {
                "id": "valid_pack",
                "version": "0.1.0",
                "status": "active",
                "capability_source": "generated_module",
            },
        },
    )
    template = pack_root / "templates" / "modules" / "valid_pack" / "module.yaml"
    template.parent.mkdir(parents=True)
    template.write_text("module_id: valid_pack\n", encoding="utf-8")

    assert load_build_context(pack_root / "context.yaml")["context_id"] == "valid_pack"
    files = resolve_templates_for_pack(pack_root, "valid_pack")
    assert files == [{"filename": "modules/valid_pack/module.yaml", "content": "module_id: valid_pack\n"}]


def test_load_and_materialization_reject_same_representative_pack(tmp_path: Path) -> None:
    from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
        ManagedCapabilityTemplateError,
        resolve_templates_for_pack,
    )

    pack_root = tmp_path / "build_context" / "invalid_pack"
    _write_yaml(
        pack_root / "context.yaml",
        {
            "context_id": "invalid_pack",
            "applies_to_workflows": ["AppGenerator"],
            "assets": [{"path": "templates", "kind": "templates"}],
            "pack": {
                "id": "invalid_pack",
                "version": "0.1.0",
                "status": "active",
                "capability_source": "generated_module",
                "hidden_injection": "reject",
            },
        },
    )
    (pack_root / "templates").mkdir()

    with pytest.raises(BuildContextError, match="pack.hidden_injection"):
        load_build_context(pack_root / "context.yaml")
    with pytest.raises(ManagedCapabilityTemplateError, match="schema validation"):
        resolve_templates_for_pack(pack_root, "invalid_pack")


@pytest.mark.parametrize(
    ("filename", "content"),
    [("config/settings.yaml.j2", "setting: [unterminated"),
     ("config/settings.json.j2", '{"setting": }')],
)
def test_materialization_rejects_invalid_rendered_format(tmp_path: Path, filename: str, content: str) -> None:
    from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
        ManagedCapabilityTemplateError,
        resolve_templates_for_pack,
    )

    pack_root = tmp_path / "example_pack"
    _write_yaml(pack_root / "context.yaml", {
        "context_id": "example_pack",
        "applies_to_workflows": ["AppGenerator"],
        "assets": [{"path": "templates", "kind": "templates"}],
        "pack": {"id": "example_pack", "version": "0.1.0", "status": "active", "capability_source": "config_file"},
    })
    template = pack_root / "templates" / filename
    template.parent.mkdir(parents=True)
    template.write_text(content, encoding="utf-8")

    with pytest.raises(ManagedCapabilityTemplateError, match="could not render valid") as error:
        resolve_templates_for_pack(pack_root, "example_pack")
    assert filename in str(error.value)



def test_a_launch_provider_cannot_decorate_a_protected_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exact rejection a live AppGenerator handoff hit.

    A hosted launch-context provider re-emitted the trusted `capability_packs`
    descriptor with operator bindings merged onto it. Admission compares the
    provider's value against a fresh registry projection and refuses any
    difference; a decorated copy is a difference. The unmodified projection is
    admitted, which is what a provider must return for protected keys.
    """
    from mozaiksai.core.data.persistence.persistence_manager import (
        _context_authority_policy_for_workflow,
    )
    from mozaiksai.core.session.build_context import load_trusted_build_context
    from mozaiksai.core.session.launcher import admit_launch_context

    root = _build_context_root(tmp_path)
    monkeypatch.setenv("MOZAIKS_BUILD_CONTEXT_PATH", str(root))
    policy = _context_authority_policy_for_workflow("AppGenerator")
    trusted = load_trusted_build_context(policy, build_context_root=root)
    assert policy.build_context_keys.intersection(trusted), "fixture must project a protected key"

    admitted = admit_launch_context("AppGenerator", dict(trusted))
    for key in policy.build_context_keys.intersection(trusted):
        assert admitted[key] == trusted[key]

    key = "capability_packs" if isinstance(trusted.get("capability_packs"), list) and trusted["capability_packs"] else next(
        iter(sorted(policy.build_context_keys.intersection(trusted)))
    )
    value = trusted[key]
    if isinstance(value, list):
        decorated = [{**value[0], "monetization_provider": "mozaiks_pay"}, *value[1:]]
    else:
        decorated = {**value, "decorated": True}

    with pytest.raises(BuildContextError, match=key):
        admit_launch_context("AppGenerator", {**trusted, key: decorated})
