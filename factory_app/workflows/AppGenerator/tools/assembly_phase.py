"""
Assembly Phase Tool

Merges outputs from multiple feature-scoped AppGenerator runs into a single
workflow bundle. The bundle is a collection of workflow YAMLs, tools, and
config_impacts artifacts consumed by mozaiks-core.

Responsibilities:
1. Collect code_files from all feature generations
2. De-duplicate by filename (last writer wins)
3. Return merged code_files list for DownloadAgent
"""
from __future__ import annotations

import json
import logging
from typing import Any

import yaml

from factory_app.workflows._shared.pack_selection import reviewed_pack_read_operation
from factory_app.workflows._shared.workflow_integration import (
    workflow_integration_metadata_from_context,
)
from factory_app.workflows.AppGenerator.tools.code_file_utils import (
    admitted_module_file_map,
    extract_code_file_entries_from_payload,
)
from factory_app.workflows.AppGenerator.tools.module_api_template import get_module_api_template
from factory_app.workflows.AppGenerator.tools.page_module_bindings import materialize_record_editor
from factory_app.workflows.AppGenerator.tools.render_auth_scaffold import materialize_auth_scaffold
from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
    resolve_managed_capability_templates,
    verified_pack_data_contracts,
    verified_pack_template_inventory,
    verified_template_module_ids,
)
from factory_app.workflows.AppGenerator.tools.workflow_result_writes import workflow_result_files
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.code_files import (
    compile_data_contract,
    materialize_collection_auth,
    materialize_data_contract,
    materialize_public_page_auth,
)
from mozaiksai.core.workflow.generator_support.design_access_policy import (
    resolve_authored_module_access_policy,
    resolve_design_access_policy,
)
from mozaiksai.core.workflow.generator_support.module_account_data import (
    materialize_module_account_handlers,
)
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    pack_owned_outputs,
    pinned_result_action_schemas,
)
from mozaiksai.core.workflow.generator_support.module_policy import materialize_module_policies
from mozaiksai.core.workflow.generator_support.module_read_actions import (
    materialize_module_read_implementations,
)
from mozaiksai.core.workflow.generator_support.module_revision import scoped_service_revision_paths
from mozaiksai.core.workflow.generator_support.module_role_grants import (
    validate_pack_permission_consumers,
    verified_pack_authorization,
)
from mozaiksai.core.workflow.generator_support.module_write_actions import (
    assert_generated_action_permissions,
    auth_contract_scopes,
    materialize_module_actions,
    materialize_module_schemas,
    materialize_module_write_implementations,
)
from mozaiksai.core.workflow.generator_support.persistence_artifacts import (
    align_migration_index_names,
)

logger = logging.getLogger(__name__)


def _storage_name(collection: dict[str, Any]) -> Any:
    """The physical collection a contract row names, as the assignment store compiler resolves it."""
    return collection.get("mongo_collection") or collection.get("name")


def _alias_identity(alias: Any) -> tuple[str, str] | None:
    """An alias row's name and target collection, or None when either is not a string."""
    if not isinstance(alias, dict):
        return None
    name = alias.get("alias")
    target = alias.get("collection")
    return (name, target) if isinstance(name, str) and isinstance(target, str) else None


#: The surface the subscription assignment store compiler declares its stores under.
_ASSIGNMENT_STORE_SURFACE = {"surface_id": "subscription_assignments", "surface_kind": "app_policy"}

_CANNOT_REPLACE = (
    "data/contract.json requires the approved DesignDocs data_contract; without it the selected "
    "packs' data contributions cannot replace a carried contract that "
)


def _is_assignment_surface(surface: dict[str, Any]) -> bool:
    return {key: surface.get(key) for key in _ASSIGNMENT_STORE_SURFACE} == _ASSIGNMENT_STORE_SURFACE


def _is_assignment_store(surface: dict[str, Any], collection: dict[str, Any]) -> bool:
    """Whether a carried collection is one the subscription assignment store compiler writes."""
    lifecycle = collection.get("lifecycle")
    return (
        _is_assignment_surface(surface) and collection.get("ownership") == _ASSIGNMENT_STORE_SURFACE
        and isinstance(lifecycle, dict) and lifecycle.get("write_mode") == "platform_sync"
        and isinstance(collection.get("data_alias"), str)
    )


def _carried_contract_conflict(content: str, composed: dict[str, Any]) -> str | None:
    """Why a carried contract is not only what selected packs and subscription stores derive, else None.

    ``composed`` is that derivation: the selected packs' contributed surfaces
    and the compiled subscription assignment store surface, on an empty base.
    Every carried surface must be one of its surfaces, with the same
    surface_kind, and hold only collections that surface declares, by name
    and physical collection. Nothing else inside such a collection is compared
    (fields, indexes, tenancy, owner_field, collection-level aliases), so a
    changed pack contribution recomposes. Every top-level alias must be one
    the derivation declares, so it targets a derived collection. Any other
    surface, collection or alias, any shared collection, and metadata the
    composition would change are the app's own. Order is not compared: a
    carried composition, such as the pack lifecycle's recomposition, may list
    the same surfaces in another order. Unreadable text never qualifies.

    The reason names the app's own data when there is any. Otherwise it names
    the derived data whose identity changed since the carried contract was
    written: a pack collection's physical collection, a surface without its
    surface_kind, or an assignment store or alias the current subscription
    contract no longer compiles. Their stored rows need an approved contract
    or a migration, never a silent re-point, so both fail closed.
    """
    try:
        carried = json.loads(content)
    except ValueError:
        return _CANNOT_REPLACE + "is not valid JSON"
    if not isinstance(carried, dict) or not all(
        isinstance(carried.get(key) or [], list) for key in ("surfaces", "aliases")
    ):
        return _CANNOT_REPLACE + "is not a data contract with surface and alias lists"
    derived = {
        surface["surface_id"]: (surface.get("surface_kind"), {
            collection.get("name"): _storage_name(collection) for collection in surface.get("collections") or []
        })
        for surface in composed.get("surfaces") or []
    }
    stores = {
        _storage_name(collection) for surface in composed.get("surfaces") or []
        for collection in surface.get("collections") or [] if _is_assignment_store(surface, collection)
    }
    owned: list[str] = []
    changed: list[str] = []
    for surface in carried.get("surfaces") or []:
        if not isinstance(surface, dict) or not isinstance(surface.get("surface_id"), str) or not isinstance(
            surface.get("collections") or [], list,
        ):
            return _CANNOT_REPLACE + "declares a malformed surface"
        surface_id, carried_kind = surface["surface_id"], surface.get("surface_kind")
        kind, collections = derived.get(surface_id, (None, None))
        if collections is None and not (_is_assignment_surface(surface) and surface.get("collections")):
            # An assignment store surface the run no longer compiles is judged by its collections.
            owned.append(f"surface {surface_id!r}")
            continue
        if collections is not None and carried_kind != kind:
            if carried_kind is None:
                changed.append(f"surface {surface_id!r} has no surface_kind, composed as {kind!r}")
            else:
                owned.append(f"surface {surface_id!r} of kind {carried_kind!r}, composed as {kind!r}")
        for collection in surface.get("collections") or []:
            if not isinstance(collection, dict) or not isinstance(collection.get("name"), str):
                return _CANNOT_REPLACE + f"declares a malformed collection in surface {surface_id!r}"
            name, storage = collection["name"], _storage_name(collection)
            if collections is not None and name in collections:
                if storage != collections[name]:
                    changed.append(
                        f"derived collection {name!r} in surface {surface_id!r} is stored in {storage!r}, "
                        f"composed as {collections[name]!r}"
                    )
            elif _is_assignment_store(surface, collection):
                stores.add(storage)
                changed.append(
                    f"subscription assignment store {name!r} in surface {surface_id!r} is not one the current "
                    "subscription contract compiles"
                )
            else:
                owned.append(f"collection {name!r} in surface {surface_id!r}")
    if carried.get("shared_collections"):
        owned.append("shared collections")
    aliases = {_alias_identity(alias) for alias in composed.get("aliases") or []} - {None}
    for alias in carried.get("aliases") or []:
        identity = _alias_identity(alias)
        if identity is None:
            return _CANNOT_REPLACE + "declares a malformed alias"
        if identity in aliases:
            continue
        if identity[1] in stores:
            changed.append(
                f"subscription assignment alias {identity[0]!r} -> {identity[1]!r} is not one the current "
                "subscription contract compiles"
            )
        else:
            owned.append(f"alias {identity[0]!r} -> {identity[1]!r}")
    metadata = set(carried) - {"version", "surfaces", "shared_collections", "aliases"}
    owned.extend(f"metadata {key!r}" for key in sorted(metadata) if carried[key] != composed.get(key))
    if owned:
        return _CANNOT_REPLACE + "holds app-owned data: " + "; ".join(owned)
    if changed:
        return (
            "data/contract.json requires the approved DesignDocs data_contract; the carried contract's derived "
            "data no longer matches the current pack/assignment composition: " + "; ".join(changed)
            + ". Reassemble with an approved DesignDocs data_contract or migrate the stored data"
        )
    return None


@reviewed_pack_read_operation
def _merge_code_files(
    feature_outputs: list[dict[str, Any]],
    *,
    build_timestamp: str | None = None,
    app_build_plan: dict[str, Any] | None = None,
    data_contract: dict[str, Any] | None = None,
    design_surface_map: dict[str, Any] | None = None,
    subscription_contract: dict[str, Any] | None = None,
    context_variables: Any = None,
    carried_contracts: tuple[str, ...] = (),
    revision_baseline: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """Merge code_files from feature outputs, deduping by filename.

    ``carried_contracts`` are ``data/contract.json`` copies the bundle carries
    from outside these outputs, such as the bound revision source's.
    """
    file_map: dict[str, str] = {}
    contract_copies = list(carried_contracts)
    for output in feature_outputs:
        for item in extract_code_file_entries_from_payload(
            output,
            build_timestamp=build_timestamp,
        ):
            filename = item.get("filename")
            content = item.get("content")
            if not filename or content is None:
                continue
            if filename == "data/contract.json":
                contract_copies.append(str(content))
            file_map[str(filename)] = str(content)
    inventory = verified_pack_template_inventory(context_variables=context_variables)
    pack_data_contracts = verified_pack_data_contracts(inventory)
    # Without an approved contract the selected packs' contributions compose onto
    # an empty base. A carried data/contract.json is not an approval, so the base
    # may replace it only when it holds nothing the app owns: only the
    # collections and aliases this composition declares, such as an earlier
    # assembly or pack lifecycle composition. Otherwise the app's own surfaces,
    # collections or aliases would be silently dropped, or a derived
    # collection's stored rows silently re-pointed; the error names which.
    # Every copy is checked, not only the one that wins the merge: a repair,
    # overlay or task copy written over the carried contract (including the
    # pack-only contract a data/contract.json owner's save writes) must not
    # launder the app's own data out of it.
    pack_only_base = data_contract is None and bool(pack_data_contracts)
    if pack_only_base:
        data_contract = {"version": "1", "surfaces": [], "shared_collections": []}
    if isinstance(data_contract, dict):
        data_contract = compile_data_contract(
            data_contract, subscription_contract=subscription_contract, context_variables=context_variables,
            pack_data_contracts=pack_data_contracts,
        )
        for carried in dict.fromkeys(contract_copies) if pack_only_base else ():
            conflict = _carried_contract_conflict(carried, data_contract)
            if conflict is not None:
                raise ValueError(conflict)
    elif subscription_contract is not None:
        assignment_contract = compile_data_contract(
            {"version": "1", "surfaces": [], "shared_collections": []},
            subscription_contract=subscription_contract, context_variables=context_variables,
        )
        if assignment_contract.get("aliases"):
            data_contract = assignment_contract
    scoped_revision = scoped_service_revision_paths(context_variables, revision_baseline or {})
    owned_paths = list(file_map)
    if pack_data_contracts:
        owned_paths.append("data/contract.json")
    if subscription_contract is not None and (data_contract or {}).get("aliases"):
        owned_paths.append("data/contract.json")
    file_map = materialize_data_contract(
        file_map, data_contract=data_contract, owned_paths=owned_paths,
        subscription_contract=subscription_contract, context_variables=context_variables,
    )
    if scoped_revision and revision_baseline is not None:
        data_path = "data/contract.json"
        before, after = revision_baseline.get(data_path), file_map.get(data_path)
        if before != after:
            if before is None or after is None or json.loads(before) != json.loads(after):
                raise ValueError("Implementation-only revision changed the carried data contract")
            file_map[data_path] = before
    file_map = materialize_collection_auth(file_map, data_contract=data_contract)
    # Selected pack manifests come from registered templates, never model tasks.
    pack_paths = pack_owned_outputs(context_variables)
    # Migration history is keyed by ID, even if a revision moves a file.
    if data_contract and app_build_plan and revision_baseline is None and (
        context_variables is None or context_variables.get("build_mode") != "revision"
    ):
        align_migration_index_names(file_map, plan=app_build_plan, excluded_paths=set(pack_paths))
    verified_pack_inputs = frozenset(
        item["filename"] for pack in inventory for item in pack["files"]
        if item["filename"] in pack_paths
        and file_map.get(item["filename"]) == item["content"]
    )
    pack_manifests = frozenset(
        path for path in verified_pack_inputs if path.startswith("modules/") and path.endswith("/module.yaml")
    )
    template_modules = verified_template_module_ids(file_map, inventory)
    # Scoped revisions carry authored module contracts. Verified partial pack
    # templates still need canonical compilation after assembly re-renders them.
    synthesis_files = {
        path: content for path, content in file_map.items()
        if not path.startswith("modules/") or (
            path.split("/")[1] not in template_modules and (not scoped_revision or path in verified_pack_inputs)
        )
    }
    # Feature outputs may carry an auth edit alongside a module. Only the
    # pre-merge admitted bundle (or the canonical scaffold) can approve scopes.
    admitted_scopes = (
        auth_contract_scopes(
            admitted_module_file_map(context_variables),
            app_build_plan=app_build_plan,
            data_contract=data_contract,
        ) if app_build_plan is not None else None
    )
    synthesis_files.update(materialize_module_actions(
        synthesis_files, app_build_plan=app_build_plan, data_contract=data_contract,
        design_surface_map=design_surface_map,
        subscription_contract=subscription_contract,
        declared_auth_scopes=admitted_scopes,
        access_policy=resolve_authored_module_access_policy(context_variables),
        pack_owned_manifest_paths=pack_manifests,
        # A page or service edit cannot change the request contract of inherited callers.
        inherited_manifest_paths=frozenset(
            path for path, content in (revision_baseline or {}).items()
            if path.endswith("/module.yaml") and synthesis_files.get(path) == content
        ),
        result_action_schemas=pinned_result_action_schemas(context_variables),
    ))
    synthesis_files.update(materialize_module_policies(synthesis_files, data_contract))
    synthesis_files.update(materialize_module_schemas(synthesis_files, app_build_plan=app_build_plan, data_contract=data_contract))
    synthesis_files.update(materialize_module_account_handlers(
        synthesis_files, app_build_plan=app_build_plan, data_contract=data_contract,
    ))
    service_paths = [
        path for task in (app_build_plan or {}).get("build_tasks") or []
        if task.get("task_type") == "business_services"
        for path in task.get("owned_paths") or []
    ]
    # Partially templated modules still receive canonical implementations.
    service_paths.extend(
        path for path in pack_paths
        if path in synthesis_files and len(parts := path.split("/")) == 4
        and parts[0] == "modules" and parts[2] == "backend"
        and parts[3] in {"handler.py", "service.py", "repo.py"}
    )
    synthesis_files.update(materialize_module_read_implementations(
        synthesis_files, app_build_plan=app_build_plan, data_contract=data_contract,
        subscription_contract=subscription_contract, owned_paths=service_paths,
    ))
    synthesis_files.update(materialize_module_write_implementations(
        synthesis_files, app_build_plan=app_build_plan, data_contract=data_contract, owned_paths=service_paths,
        subscription_contract=subscription_contract,
        access_policy=resolve_authored_module_access_policy(context_variables),
        design_surface_map=design_surface_map,
    ))
    file_map.update(synthesis_files)
    if "app.json" in file_map:
        approved_policy = resolve_design_access_policy(context_variables)
        pack_authorization = verified_pack_authorization(context_variables) if approved_policy and approved_policy["grants"] else None
        if pack_authorization and approved_policy is not None:
            validate_pack_permission_consumers(
                file_map, approved_policy, data_contract=data_contract, pack_authorization=pack_authorization,
            )
        # Model outputs cannot set scopes or provider behavior while approved
        # roles are compiled. Render exclusively from the admitted auth source.
        candidate_auth = file_map.pop("config/auth.yaml", None)
        admitted_auth = admitted_module_file_map(context_variables).get("config/auth.yaml")
        if admitted_auth is not None:
            file_map["config/auth.yaml"] = admitted_auth
        file_map.update(materialize_auth_scaffold(
            file_map, data_contract=data_contract, design_surface_map=design_surface_map,
            access_policy=approved_policy, auth_mode=(app_build_plan or {}).get("auth_mode"),
            pack_authorization=pack_authorization,
        ))
        if candidate_auth is not None:
            allowed_auth = [yaml.safe_load(file_map.get("config/auth.yaml", "null"))]
            if admitted_auth is not None:
                allowed_auth.append(yaml.safe_load(admitted_auth))
            if yaml.safe_load(candidate_auth) not in allowed_auth:
                raise ValueError("Generated assembly cannot author config/auth.yaml; only admitted auth and the approved scaffold may supply it")
        if app_build_plan is not None:
            final_grants = auth_contract_scopes(file_map, app_build_plan=app_build_plan, data_contract=data_contract)
            modules_to_check = file_map if scoped_revision else synthesis_files
            for path, content in modules_to_check.items():
                if path.startswith("modules/") and path.endswith("/module.yaml") and path not in pack_manifests:
                    assert_generated_action_permissions(path.split("/")[1], yaml.safe_load(content), app_build_plan, final_grants)
        file_map.setdefault("ui/lib/moduleApi.js", get_module_api_template())
        materialize_record_editor(file_map)
    # Pages follow the final auth decision, so this runs after the auth scaffold.
    unchanged_baseline = frozenset(path for path, content in (revision_baseline or {}).items() if file_map.get(path) == content)
    file_map = materialize_public_page_auth(file_map, preserved_paths=frozenset(pack_paths) | unchanged_baseline)
    return [{"filename": name, "content": content} for name, content in sorted(file_map.items())]


def compiled_pack_module_templates(
    *, context_variables: Any, data_contract: dict[str, Any] | None,
    subscription_contract: dict[str, Any] | None,
) -> dict[str, str]:
    """Replay assembly on verified pack sources, never on candidate bundle bytes.

    Partial module templates receive canonical reads from approved data, and
    approved subscription selections compile gates even on complete templates.
    Integrity checks compare against this same compiler output; provenance or
    a candidate's own manifests cannot authorize a different implementation.
    """
    from factory_app.workflows._shared.pack_selection import selected_pack_rows

    from .module_entitlement_gates import apply_entitlement_gates

    resolved = resolve_managed_capability_templates(
        selected_pack_rows(context_variables), context_variables=context_variables,
    )
    templates = [
        file for file in resolved
        if file["filename"].startswith("modules/")
    ]
    files = _merge_code_files(
        [{"code_files": templates}],
        app_build_plan=detach(context_variables.get("app_build_plan")),
        data_contract=data_contract,
        design_surface_map=detach(context_variables.get("design_surface_map")),
        subscription_contract=subscription_contract,
        context_variables=context_variables,
    )
    files = apply_entitlement_gates(files, context_variables=context_variables, require_all_modules=False)
    return {file["filename"]: file["content"] for file in files if file["filename"].startswith("modules/")}


async def assemble_features(
    app_id: str,
    feature_outputs: list[dict[str, Any]],
    *,
    build_timestamp: str | None = None,
    app_build_plan: dict[str, Any] | None = None,
    data_contract: dict[str, Any] | None = None,
    design_surface_map: dict[str, Any] | None = None,
    subscription_contract: dict[str, Any] | None = None,
    context_variables: Any = None,
    carried_contracts: tuple[str, ...] = (),
    revision_baseline: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Merge feature outputs into a single workflow bundle.

    Args:
        app_id: The parent application ID
        feature_outputs: List of outputs from AppGenerator(feature scope)
        carried_contracts: data/contract.json copies carried from outside the outputs

    Returns:
        {
            "success": bool,
            "code_files": [...],  # All merged files
            "message": str,
        }
    """
    # The workflow tool owns failure reporting. A failed materializer must not
    # become an empty bundle that later checks mistake for successful assembly.
    merged_files = _merge_code_files(
        feature_outputs or [],
        build_timestamp=build_timestamp,
        app_build_plan=app_build_plan,
        data_contract=data_contract,
        design_surface_map=design_surface_map,
        subscription_contract=subscription_contract,
        context_variables=context_variables,
        carried_contracts=carried_contracts,
        revision_baseline=revision_baseline,
    )
    file_map = {file["filename"]: file["content"] for file in merged_files}
    result_changes = workflow_result_files(file_map, workflow_integration_metadata_from_context(context_variables))
    if result_changes:
        scoped = scoped_service_revision_paths(context_variables, revision_baseline or {})
        protected = result_changes.keys() & pack_owned_outputs(context_variables)
        if scoped:
            protected |= result_changes.keys() - scoped
        if protected:
            raise ValueError(f"Workflow result requires owned build paths: {sorted(protected)}")
        file_map.update(result_changes)
        merged_files = [{"filename": name, "content": content} for name, content in sorted(file_map.items())]
    logger.info(
        "Assembled %d feature outputs into %d files",
        len(feature_outputs or []),
        len(merged_files),
    )
    return {
        "success": True,
        "code_files": merged_files,
        "message": f"Assembled {len(merged_files)} files",
    }

