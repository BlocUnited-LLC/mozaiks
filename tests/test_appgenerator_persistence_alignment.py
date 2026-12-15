from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import yaml

ROOT = Path(__file__).resolve().parents[1]
APPGEN = ROOT / "factory_app" / "workflows" / "AppGenerator"
APPGEN_CATALOGS = ROOT / "factory_app" / "build_context" / "AppGenerator"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _agent_block(agent_name: str) -> str:
    text = _read(APPGEN / "agents.yaml")
    marker = f"- name: {agent_name}"
    start = text.index(marker)
    next_start = text.find("\n- name: ", start + len(marker))
    if next_start == -1:
        return text[start:]
    return text[start:next_start]


def test_database_agent_uses_intent_artifacts_not_live_database_tools() -> None:
    block = _agent_block("DatabaseAgent")

    assert "data_contract" in block
    assert "data/contract.json" in block
    assert "data/migrations/{migration_id}.json" in block
    assert "Never emit `config/data.json`" in block
    assert "pending_schema_migration" in block

    for tool_name in (
        "provision_database",
        "apply_database_schema",
        "seed_database",
        "fetch_current_schema",
        "apply_schema_migration",
    ):
        assert tool_name not in block

    assert "backend/database/seed.json" not in block
    removed_schema_refs = [
        line.strip()
        for line in block.splitlines()
        if "backend/database/schema.json" in line
    ]
    assert removed_schema_refs == [
        "- Do not emit removed `backend/database/schema.json` or seed files."
    ]
    assert "ctx.persistence.collection(module_id, collection_name)" in block
    assert "Generated repo code must not assume `ctx.db` exists" not in block


def test_model_agent_targets_backend_schemas_py_not_backend_models() -> None:
    block = _agent_block("ModelAgent")

    assert "backend/schemas.py" in block
    assert "backend/models" not in block
    assert "models.py" not in block


def test_structured_outputs_align_with_persistence_contract() -> None:
    data = yaml.safe_load(_read(APPGEN / "structured_outputs.yaml"))
    database_output = data["models"]["DatabaseOutput"]["fields"]
    database_file = data["models"]["DatabaseArtifactFile"]["fields"]
    model_file = data["models"]["ModelFile"]["fields"]
    task_type_values = data["models"]["AppBuildTask"]["fields"]["task_type"]["values"]
    text = _read(APPGEN / "structured_outputs.yaml")

    assert "persistence_contract" in task_type_values
    assert "pending_schema_migration" in database_output
    assert "data_contract_json" in database_file["kind"]["values"]
    assert "data_migration_json" in database_file["kind"]["values"]
    assert "backend/schemas.py" in model_file["path"]["description"]

    assert "backend/models/" not in text
    assert "backend/database/schema.json" not in text
    assert "backend/database/seed.json" not in text
    assert "schema_json" not in text
    assert "seed_json" not in text
    assert "ctx.persistence.collection(module_id, collection_name)" in text
    assert "must not use ctx.db" in text
    assert "must not import get_mongo_client" in text


def test_file_contracts_define_canonical_persistence_and_ban_removed_paths() -> None:
    text = _read(APPGEN_CATALOGS / "file_contracts.yaml")
    data = yaml.safe_load(text)
    persistence = data["task_contracts"]["persistence_contract"]
    constraints = "\n".join(persistence["hard_constraints"])

    assert persistence["required_outputs"] == ["data/contract.json"]
    assert "data/migrations/{migration_id}.json" in persistence["optional_outputs"]
    assert "modules/{module_id}/backend/repo.py" in persistence["downstream_backend_defaults"]
    assert "modules/{module_id}/backend/schemas.py" in persistence["downstream_backend_defaults"]
    assert "modules/{module_id}/backend/policy.py" in persistence["downstream_backend_defaults"]

    assert "Do not emit backend/models.py." in constraints
    assert "Do not emit backend/models/*.py." in constraints
    assert "Do not emit backend/database/schema.json." in constraints
    assert "Do not emit backend/database/seed.json." in constraints
    assert "ctx.persistence.collection(module_id, collection_name)" in constraints
    assert "must not use ctx.db" in constraints
    assert "must not import or call get_mongo_client()" in constraints
    assert "must not hardcode database names" in constraints
    assert "config/data.json is a removed path" in constraints
    assert "config/data_migrations is a removed path" in constraints


def test_app_plan_agent_explicitly_forbids_legacy_config_data_path() -> None:
    block = _agent_block("AppPlanAgent")

    assert "data/contract.json" in block
    assert "`config/data.json` is a removed path" in block
    assert "config/data_migrations" not in block


def test_persistence_serializer_identity_agrees_across_planner_schema_and_catalog() -> None:
    fields = yaml.safe_load(_read(APPGEN / "structured_outputs.yaml"))["models"]["AppBuildTask"]["fields"]
    constraints = yaml.safe_load(_read(APPGEN_CATALOGS / "file_contracts.yaml"))["task_contracts"]["persistence_contract"]["hard_constraints"]
    guidance = (_agent_block("AppPlanAgent"), fields["task_type"]["description"],
                fields["surface_id"]["description"], "\n".join(constraints))
    for text in guidance:
        assert "surface_id=data_contract" in text
        assert "capability_pack_id=null" in text
    assert "`initial_agent: DatabaseAgent`" in guidance[0]
    for text in guidance[1:]:
        assert "initial_agent=DatabaseAgent" in text
    assert "data/contract.json serializer" in fields["capability_pack_id"]["description"]


def test_service_agent_treats_runtime_persistence_as_ownership_boundary() -> None:
    block = _agent_block("ServiceAgent")
    assert "Runtime `context.persistence.collection(module_id, collection_name)` enforces" in block
    assert "every read, count, update, delete, and aggregate" in block
    assert "omit owner fields on creation rather than inventing owner_id" in block
    assert "calling them is not required for enforcement" in block
    assert "no implicit admin or cross-owner bypass" in block
    assert "Do not access raw Mongo collections" in block
    assert "must not import or call `get_mongo_client()`" in block


def test_service_agent_gets_the_injected_query_contract_and_runtime_write_semantics() -> None:
    from factory_app.workflows.AppGenerator.tools.hook_file_contract_context import (
        _build_file_contracts_body,
    )

    contracts = yaml.safe_load(_read(APPGEN_CATALOGS / "file_contracts.yaml"))
    agent = SimpleNamespace(name="ServiceAgent", context_variables={"current_build_task": {
        "capability_pack_id": "tasks", "owned_paths": ["modules/tasks/backend/repo.py"],
    }})
    prompt = _build_file_contracts_body(agent, contracts)
    constraints = "\n".join(contracts["task_contracts"]["module_contract"]["hard_constraints"])
    for guidance in (prompt, _agent_block("ServiceAgent"), constraints):
        assert "app_id" in guidance and "await collection.find_one({})" in guidance
    assert "insert_one stamps app_id" in prompt
    assert "runtime prepends the scoped match" in prompt
    assert "re-read by stable record key" in prompt


def test_service_agent_distinguishes_final_inventory_from_model_source() -> None:
    block = _agent_block("ServiceAgent")
    assert "final backend artifact inventory, including code-rendered files" in block
    assert "authoritative list of backend stub files to implement" not in block
    assert "Omit policy.py and schemas.py from python_files" in block
    assert "ServiceOutput has no `code_files` field" in block
    planner = _agent_block("AppPlanAgent")
    assert "In task initial_message, distinguish final artifact ownership from model implementation" in planner
    assert "Keep their owned_paths, but never ask a worker to generate their source or placeholder stubs" in planner


def test_injected_catalogs_assign_collection_scope_to_runtime() -> None:
    contracts = yaml.safe_load(_read(APPGEN_CATALOGS / "file_contracts.yaml"))
    constraints = "\n".join(contracts["task_contracts"]["module_contract"]["hard_constraints"])
    assert "Runtime persistence owns collection tenancy enforcement" in constraints
    assert "runtime adds ownership scope before the pipeline" in constraints
    assert "foreign collection stages, or aggregation writes" in constraints
    archetypes = _read(APPGEN_CATALOGS / "module_archetypes.yaml")
    assert "every operation using the authenticated principal" in archetypes
    assert "optional preflight using ctx.persistence.principal" in archetypes


def test_file_contracts_keep_repo_as_only_persistence_layer() -> None:
    data = yaml.safe_load(_read(APPGEN_CATALOGS / "file_contracts.yaml"))
    module_constraints = "\n".join(
        data["task_contracts"]["module_contract"]["hard_constraints"]
    )
    persistence_constraints = "\n".join(
        data["task_contracts"]["persistence_contract"]["hard_constraints"]
    )
    constraints = f"{module_constraints}\n{persistence_constraints}"

    assert "Do not put DB access in backend/handler.py." in constraints
    assert "backend/handler.py must not contain persistence logic." in constraints
    assert "Do not put raw persistence logic in backend/service.py." in constraints
    assert "backend/service.py calls repo.py" in constraints
    assert "backend/repo.py must use module_id/declared collection name" in constraints


def test_service_agent_guides_repo_to_ctx_persistence() -> None:
    block = _agent_block("ServiceAgent")

    assert "context.persistence.collection(module_id, collection_name)" in block
    assert "context.persistence" in block
    assert "`backend/repo.py` is the only generated backend layer" in block
    assert "must not use `ctx.db` or `context.db`" in block
    assert "must not import or call `get_mongo_client()`" in block
    assert "must not hardcode database names" in block
    assert 'getattr(context, "db", None)' not in block
    assert "requires context.db" not in block
    assert "get_database()" in block


def test_service_agent_repo_example_uses_ctx_persistence() -> None:
    block = _agent_block("ServiceAgent")

    assert 'getattr(context, \\"persistence\\", None)' in block
    assert 'persistence.collection(\\"task_manager\\", \\"tasks\\")' in block
    assert "data_contract.surfaces[*].collections[*]" in block
    assert 'getattr(context, \\"db\\", None)' not in block
    assert "get_mongo_client" in block


def _generated_persistent_module_fixture() -> tuple[dict, dict[str, str]]:
    intent = {
        "schema_version": "mozaiks.data_contract.v1",
        "surfaces": [
            {
                "surface_id": "projects",
                "surface_kind": "module",
                "collections": [
                    {
                        "module_id": "projects",
                        "name": "projects",
                        "indexes": [
                            {
                                "name": "owner_created_at",
                                "keys": [
                                    {"field": "owner_id", "order": 1},
                                    {"field": "created_at", "order": -1},
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
    }
    files = {
        "modules/projects/backend/repo.py": """
class ProjectsRepo:
    async def _collection(self, ctx):
        persistence = getattr(ctx, "persistence", None)
        if persistence is None:
            raise RuntimeError("Persistence is not available for this app context.")
        return persistence.collection("projects", "projects")

    async def list_projects(self, ctx, *, query=None, limit=50):
        collection = await self._collection(ctx)
        return await collection.find_many(query or {}, limit=limit)
""",
        "modules/projects/backend/service.py": """
from .repo import ProjectsRepo


class ProjectsService:
    def __init__(self, repo=None):
        self.repo = repo or ProjectsRepo()

    async def list_projects(self, ctx, *, query=None):
        return await self.repo.list_projects(ctx, query=query)
""",
        "modules/projects/backend/handler.py": """
from .service import ProjectsService


class ProjectsHandler:
    def __init__(self):
        self.service = ProjectsService()

    async def list_projects(self, ctx, **payload):
        return await self.service.list_projects(ctx, query=payload)
""",
        "modules/projects/backend/schemas.py": """
from typing import TypedDict


class ProjectRecord(TypedDict):
    project_id: str
    owner_id: str
    created_at: str
""",
    }
    return intent, files


def test_generated_repo_fixture_uses_ctx_persistence_only() -> None:
    _, files = _generated_persistent_module_fixture()
    repo = files["modules/projects/backend/repo.py"]

    assert "persistence.collection" in repo
    assert 'collection("projects", "projects")' in repo
    assert "ctx.db" not in repo
    assert "context.db" not in repo
    assert "get_mongo_client" not in repo


def test_generated_repo_fixture_matches_data_contract_collection() -> None:
    intent, files = _generated_persistent_module_fixture()
    repo = files["modules/projects/backend/repo.py"]

    match = re.search(r'collection\("([^"]+)",\s*"([^"]+)"\)', repo)
    assert match is not None
    repo_key = match.group(1), match.group(2)

    collections = intent["surfaces"][0]["collections"]
    intent_keys = {
        (collection["module_id"], collection.get("entity_name") or collection["name"])
        for collection in collections
    }
    assert repo_key in intent_keys


def test_generated_service_and_handler_do_not_touch_persistence_directly() -> None:
    _, files = _generated_persistent_module_fixture()

    assert "persistence" not in files["modules/projects/backend/service.py"]
    assert "persistence" not in files["modules/projects/backend/handler.py"]
    assert "repo." in files["modules/projects/backend/service.py"]
    assert "service." in files["modules/projects/backend/handler.py"]


def test_generated_schema_fixture_remains_canonical_and_models_are_forbidden() -> None:
    _, files = _generated_persistent_module_fixture()

    assert "modules/projects/backend/schemas.py" in files
    assert all("backend/models.py" not in path for path in files)
    assert all("backend/models/" not in path for path in files)


def test_design_docs_owns_the_data_contract_model() -> None:
    models = yaml.safe_load(_read(APPGEN.parent / "DesignDocs/structured_outputs.yaml"))["models"]
    assert "surfaces" in models["DataContractBundle"]["fields"]
    assert {"entity", "tenancy", "owner_field", "scope"} <= models["DataContractCollection"]["fields"].keys()
    app_models = yaml.safe_load(_read(APPGEN / "structured_outputs.yaml"))["models"]
    assert not any(name.startswith("DataContract") for name in app_models)


def test_database_agent_output_example_contains_no_placeholder_content() -> None:
    """DatabaseAgent output format example must not use '{...}' as content.

    A literal '{...}' placeholder in the output example teaches the LLM to write
    '{...}' into data.json rather than real JSON. The example must show the actual
    DataContract JSON shape.
    """
    block = _agent_block("DatabaseAgent")
    output_section_start = block.index("[OUTPUT FORMAT]")
    output_section = block[output_section_start:]

    # Check that the greenfield content example isn't a bare placeholder
    assert '"{...}"' not in output_section, (
        "DatabaseAgent [OUTPUT FORMAT] must not use '{...}' as a content placeholder. "
        "Provide a real DataContract JSON example with surfaces, surface_id, collections."
    )
    assert "Code serializes the approved DesignDocs data contract" in output_section
    assert '"database_files": []' in output_section


def test_module_archetypes_do_not_reference_removed_manifest_or_model_paths() -> None:
    text = _read(APPGEN_CATALOGS / "module_archetypes.yaml")
    domain_hook_text = _read(APPGEN / "tools" / "hook_domain_catalog_context.py")

    assert "channels.yaml" not in text.replace("Do not emit channels.yaml", "")
    assert "states.yaml" not in text
    assert "transitions.yaml" not in text
    assert "backend/models/" not in text
    assert "models.py" not in text
    assert not (APPGEN / "tools" / "hook_scope_transform.py").exists()
    assert '"channels.yaml"' not in domain_hook_text
    assert "Include channels.yaml only" not in domain_hook_text


def test_database_endpoint_tools_are_not_registered_or_required_by_prompts() -> None:
    tools = yaml.safe_load(_read(APPGEN / "tools.yaml"))["tools"]
    tool_names = {item["function"] for item in tools}

    database_block = _agent_block("DatabaseAgent")
    for name in ("provision_database", "apply_database_schema", "seed_database"):
        assert name not in tool_names
        assert name not in database_block


def test_schema_save_and_download_paths_are_canonical() -> None:
    save_schema = _read(APPGEN / "tools" / "save_app_schema.py")
    generate_download = _read(APPGEN / "tools" / "generate_and_download.py")

    assert '"data" / "contract.json"' in save_schema
    assert "data/contract.json" in save_schema
    assert "data/migrations" in generate_download


def test_docs_state_ctx_persistence_is_runtime_supported() -> None:
    docs = "\n".join(
        _read(path)
        for path in (
            ROOT / "docs" / "architecture" / "builder" / "data-contract-and-revision-contract.md",
            ROOT / "docs" / "architecture" / "modules-systems" / "module-system.md",
            ROOT / "docs" / "architecture" / "app" / "platform-authoring.md",
            ROOT / "docs" / "architecture" / "foundations" / "events-and-data" / "persistence-and-artifact-storage.md",
            ROOT / "AGENTS.md",
            ROOT / "CLAUDE.md",
            ROOT / "docs" / "agent-engineering-contract.md",
        )
    )

    assert "`ctx.persistence`" in docs
    assert "ctx.persistence.collection(module_id, collection_name)" in docs
    assert "`ctx.db` remains absent and non-canonical" in docs
    assert "must not require `ctx.db`" in docs
    assert "backend/schemas.py" in docs
    assert "data/contract.json" in docs
    assert "data/migrations/{migration_id}.json" in docs


def test_add_module_skill_repo_example_uses_ctx_persistence() -> None:
    skill = _read(ROOT / ".claude" / "skills" / "add-module" / "SKILL.md")
    start = skill.index("### 11. Write `backend/repo.py`")
    end = skill.index("### 12. Write `backend/service.py`", start)
    repo_section = skill[start:end]

    assert 'getattr(ctx, "persistence", None)' in repo_section
    assert 'persistence.collection("{name}", "{name}")' in repo_section
    assert "app/data/contract.json" in repo_section
    assert "ctx.db" in repo_section
    assert "Do not use" in repo_section
    assert "get_mongo_client" in repo_section
    assert "from mozaiksai.core.core_config import get_mongo_client" not in repo_section
    assert 'getattr(ctx, "db", None)' not in repo_section

