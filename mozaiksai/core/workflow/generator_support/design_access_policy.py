"""Read reviewed role grants from the bound persisted DesignDocs summary."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from typing import Any, cast

from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.data_contract_fields import canonical_write_fields
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    all_module_actions,
    approved_workflow_surface_ids,
    canonical_write_action_id,
    canonical_write_operations,
    ungated_module_actions,
)
from mozaiksai.core.workflow.generator_support.module_entitlement_gates import (
    approved_subscription_gates,
    resolve_subscription_contract,
)
from mozaiksai.core.workflow.generator_support.module_read_grants import (
    ReadGrantAction,
    ReviewedPageReadGrants,
    reviewed_read_grant_actions,
)
from mozaiksai.core.workflow.generator_support.module_role_grants import (
    DesignAccessPolicy,
    GrantCollectionIndex,
    PackAuthorization,
    ReviewedPackIdentity,
    compiled_role_grants,
    validate_access_policy,
    verified_pack_authorization,
)
from mozaiksai.core.workflow.generator_support.page_action_bindings import design_page_write_actions


def validate_design_page_roles(experience_spec: Any, policy: dict[str, Any]) -> dict[str, list[str] | None]:
    """Close the existing page.roles references against the proposed role inventory."""
    if experience_spec is None:
        return {}
    spec = detach(experience_spec)
    if not isinstance(spec, dict) or not isinstance(spec.get("pages"), list):
        raise ValueError("Page role restrictions require an ExperienceSpec page inventory")
    known = {role["role_id"] for role in policy["roles"]}
    result: dict[str, list[str] | None] = {}
    for page in spec["pages"]:
        route = page.get("route") if isinstance(page, dict) else None
        if not isinstance(route, str) or not route.startswith("/") or route in result:
            raise ValueError("Page role restrictions require unique canonical page routes")
        roles = page.get("roles")
        if roles is not None:
            if not isinstance(roles, list) or any(not isinstance(role, str) for role in roles):
                raise ValueError(f"Page {route!r} roles must be a string list or null")
            unknown = sorted(set(roles) - known)
            if unknown:
                raise ValueError(f"Page {route!r} names roles absent from access_policy: {unknown}")
            if page.get("ui_surface") == "custom_react_page" and len(set(roles)) > 1:
                raise ValueError(f"Custom page {route!r} cannot project multiple roles through requiresRole")
            roles = sorted(roles)
        result[route] = roles
    return dict(sorted(result.items()))


def explicit_module_writes(data_contract: Any) -> list[dict[str, Any]]:
    """The collection actions and input fields a DesignDocs owner is asked to approve."""
    result = []
    for module, _, collection in iter_data_contract_collections(data_contract):
        writes = canonical_write_fields(collection)
        if writes is not None:
            result.append({
                "module": module, "collection": collection["name"],
                "actions": {canonical_write_action_id(collection["entity"], op): list(fields) for op, fields in writes.items()},
            })
    return sorted(result, key=lambda row: (row["module"], row["collection"]))


def collection_read_grants(data_contract: Any) -> list[dict[str, str]]:
    return sorted((
        {"module": module, "collection": collection["name"], "read_grant": collection["read_grant"]}
        for module, _, collection in iter_data_contract_collections(data_contract)
        if collection.get("read_grant")
    ), key=lambda row: (row["module"], row["collection"]))


def access_policy_sha256(
    policy: dict[str, Any], experience_spec: Any = None, *, pack_identities: Any = None, module_writes: Any = None,
    read_grants: Any = None,
) -> str:
    reviewed: dict[str, Any] = {"access_policy": policy, "page_roles": validate_design_page_roles(experience_spec, policy)}
    if pack_identities:
        identities = [ReviewedPackIdentity.model_validate(row).model_dump() for row in pack_identities]
        if len({row["pack_id"] for row in identities}) != len(identities):
            raise ValueError("access_policy review repeats a pack identity")
        reviewed["pack_identities"] = sorted(identities, key=lambda row: row["pack_id"])
    if module_writes:
        reviewed["module_writes"] = module_writes
    if read_grants:
        reviewed["read_grants"] = read_grants
    encoded = json.dumps(reviewed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _resolve_reviewed_design(context: Any) -> tuple[
    dict[str, Any] | None, dict[str, Any] | None, PackAuthorization | None,
]:
    """Ignore candidate state; only the immutable data-reference may grant roles.

    A CURRENT summary is not proof of owner review. Genesis summaries become
    CURRENT on save, so the review receipt and its exact policy digest are also
    required. A reviewed refinement draft belongs only to its bound build.
    """
    if context is None:
        return None, None, None
    build_record = detach(context.get("design_docs_build_artifact"))
    record = build_record if build_record is not None else detach(context.get("design_docs_artifact"))
    candidate = detach(context.get("access_policy"))
    if record is None:
        if collection_read_grants(detach(context.get("data_contract"))):
            raise ValueError("Collection read grants require a reviewed DesignDocs artifact")
        if explicit_module_writes(detach(context.get("data_contract"))):
            raise ValueError("Explicit module writes require a reviewed DesignDocs artifact")
        if isinstance(candidate, dict) and candidate.get("grants"):
            raise ValueError("access_policy grants have no reviewed DesignDocs artifact")
        spec = detach(context.get("experience_spec"))
        if isinstance(spec, dict) and any(page.get("roles") for page in spec.get("pages", []) if isinstance(page, dict)):
            raise ValueError("Page role restrictions have no reviewed DesignDocs artifact")
        return None, None, None
    binding = RunBuildBinding.model_validate(detach(context.get("run_build_binding")))
    if not isinstance(record, dict) or (
        record.get("app_id") != binding.target_app_id
        or record.get("build_family") != "design_docs"
        or record.get("build_key") != "design_docs"
        or record.get("source_workflow") != "DesignDocs"
    ):
        raise ValueError("access_policy artifact does not belong to this app's DesignDocs")
    commit = record.get("commit_metadata") or {}
    summary = (commit.get("metadata") or {}).get("summary_payload")
    if not isinstance(summary, dict):
        raise ValueError("access_policy artifact has no design summary")
    module_writes = explicit_module_writes(summary.get("data_contract"))
    read_grants = collection_read_grants(summary.get("data_contract"))
    if "access_policy" not in summary:
        if read_grants or collection_read_grants(detach(context.get("data_contract"))):
            raise ValueError("Collection read grants require a DesignDocs owner review")
        if module_writes:
            raise ValueError("Explicit module writes require a DesignDocs owner review")
        if isinstance(candidate, dict) and candidate.get("grants"):
            raise ValueError("access_policy grants are absent from the reviewed design")
        validate_design_page_roles(summary.get("experience_spec"), {"roles": [], "grants": []})
        return None, None, None
    review = summary.get("access_policy_review")
    reviewed_packs = review.get("pack_identities") if isinstance(review, dict) else None
    if reviewed_packs is not None and not isinstance(reviewed_packs, list):
        raise ValueError("access_policy review pack identities must be an explicit list")
    raw_policy = DesignAccessPolicy.model_validate(
        summary["access_policy"] if summary["access_policy"] is not None else {"roles": [], "grants": []},
    ).model_dump()
    if not isinstance(review, dict) or (
        review.get("policy_sha256") != access_policy_sha256(
            raw_policy, summary.get("experience_spec"), pack_identities=reviewed_packs, module_writes=module_writes,
            read_grants=read_grants,
        )
        or review.get("target_app_id") != binding.target_app_id
        or not review.get("build_id")
    ):
        raise ValueError("access_policy review does not match the persisted policy, page roles, pack identities or module writes; review DesignDocs again")
    # Only the reviewed choices select sources. An expanded workflow registry
    # describes availability and cannot add packs to an existing approval.
    pack_authorization = verified_pack_authorization(context, selection=reviewed_packs or [])
    current_packs = [identity.model_dump() for identity in pack_authorization.identities]
    recorded = [ReviewedPackIdentity.model_validate(row).model_dump() for row in (reviewed_packs or [])]
    if sorted(recorded, key=lambda row: row["pack_id"]) != current_packs:
        raise ValueError("access_policy review does not match the selected pack identities; review DesignDocs again")
    policy = validate_access_policy(
        raw_policy, data_contract=summary.get("data_contract"),
        design_surface_map=summary.get("surface_map"), pack_authorization=pack_authorization,
    )
    page_roles = validate_design_page_roles(summary.get("experience_spec"), policy)
    if build_record is not None and review["build_id"] != binding.build_id:
        raise ValueError("access_policy projection belongs to a different build")
    if binding.phase == "genesis" and review["build_id"] != binding.build_id:
        raise ValueError("access_policy genesis review belongs to a different build")
    if record.get("lifecycle_status") == "draft":
        if review["build_id"] != binding.build_id:
            raise ValueError("access_policy draft belongs to a different build")
    elif record.get("lifecycle_status") != "current":
        raise ValueError("access_policy artifact is not current or this build's reviewed draft")
    if module_writes or read_grants or current_packs or policy["grants"] or any(page_roles.values()):
        if (
            review.get("status") != "approved" or not review.get("review_id")
            or not review.get("reviewed_by")
            or review.get("reviewed_by") != commit.get("author_user_id")
        ):
            raise ValueError("access_policy grants, page restrictions and explicit module writes require explicit owner approval")
    elif review.get("status") not in {"approved", "not_required"}:
        raise ValueError("access_policy review is not complete")
    # Downstream code must compile the same collection and action identities
    # that were reviewed, rather than borrowing grants for a different draft.
    for key, field in (("data_contract", "data_contract"), ("design_surface_map", "surface_map"),
                       ("experience_spec", "experience_spec")):
        supplied = detach(context.get(key))
        if supplied is not None and supplied != summary.get(field):
            raise ValueError(f"access_policy approved design does not match {key}")
    return policy, summary, pack_authorization


def resolve_design_access_policy(context: Any) -> dict[str, Any] | None:
    return _resolve_reviewed_design(context)[0]


def resolve_design_role_projection(context: Any) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Compile the displayed role permissions from the same review as their grant anchors."""
    policy, summary, authorization = _resolve_reviewed_design(context)
    if policy is None or summary is None:
        return policy, []
    roles = compiled_role_grants(policy, data_contract=summary.get("data_contract"), pack_authorization=authorization)
    return policy, roles


def resolve_reviewed_pack_selection(context: Any) -> list[dict[str, Any]]:
    """Resolve choices through the same bound artifact and review as its grants.

    Missing reviewed identities authorize no reusable packs. A later plan that
    wants to materialize any must obtain a new explicit design review.
    """
    _, summary, _ = _resolve_reviewed_design(context)
    if summary is None:
        return []
    return cast(list[dict[str, Any]], detach(summary["access_policy_review"].get("pack_identities") or []))


def resolve_authored_module_access_policy(context: Any) -> dict[str, Any] | None:
    """Project the reviewed policy to generated modules; pack manifests remain pack-owned."""
    policy, summary, authorization = _resolve_reviewed_design(context)
    if policy is None or summary is None:
        return policy
    pack_modules = set(authorization.actions) if authorization is not None else set()
    if not pack_modules or not policy["grants"]:
        return policy
    collections = GrantCollectionIndex(summary["data_contract"], authorization)
    return {
        **policy,
        "grants": [
            grant for grant in policy["grants"]
            if collections.resolve(grant["collection"])[0] not in pack_modules
        ],
    }


def resolve_design_page_roles(context: Any) -> dict[str, list[str] | None] | None:
    policy, summary, _ = _resolve_reviewed_design(context)
    if policy is None or summary is None or summary.get("experience_spec") is None:
        return None
    return validate_design_page_roles(summary.get("experience_spec"), policy)


def resolve_reviewed_page_writes(context: Any) -> dict[str, list[dict[str, str]]]:
    """Explicit submit/delete identities from the bound design, independent of roles and layout."""
    _, summary, _ = _resolve_reviewed_design(context)
    experience = (summary or {}).get("experience_spec") or {}
    form_actions = {
        (module, canonical_write_action_id(collection["entity"], operation))
        for module, kind, collection in iter_data_contract_collections((summary or {}).get("data_contract"))
        if kind == "module"
        for operation in canonical_write_operations(collection) if operation in {"create", "update"}
    }
    form_actions.update(
        (surface["surface_id"], action)
        for surface in ((summary or {}).get("surface_map") or {}).get("surfaces") or []
        if surface.get("surface_kind") == "module" and surface.get("owner") == "app"
        for action in surface.get("owned_mutations") or []
    )
    required: dict[str, list[dict[str, str]]] = {}
    for page in experience.get("pages") or []:
        if page.get("ui_surface") != "declarative_page":
            continue
        route = page["route"]
        writes = design_page_write_actions(page, form_actions=form_actions)
        if writes:
            required[route] = writes
    return required


def reviewed_page_read_grants(context: Any) -> ReviewedPageReadGrants:
    """Place native sharing actions only on their owner-reviewed page controls."""
    if context is None:
        return ReviewedPageReadGrants()
    record = detach(context.get("design_docs_build_artifact") or context.get("design_docs_artifact")) or {}
    persisted = ((record.get("commit_metadata") or {}).get("metadata") or {}).get("summary_payload") or {}
    if not collection_read_grants(persisted.get("data_contract")) and not collection_read_grants(detach(context.get("data_contract"))):
        return ReviewedPageReadGrants()
    policy, summary, packs = _resolve_reviewed_design(context)
    if not summary:
        return ReviewedPageReadGrants()
    surfaces = summary["surface_map"]
    index = GrantCollectionIndex(summary["data_contract"], packs)
    grants: dict[tuple[str, str], ReadGrantAction] = {}
    owner_pages = {
        s["surface_id"]: set(s.get("owned_pages") or []) for s in surfaces["surfaces"]
        if s.get("surface_kind") == "module" and s.get("owner") == "app"
    }
    for (module, _), collection in index.collections.items():
        if packs and module in packs.actions:
            continue
        for name, grant in reviewed_read_grant_actions(module, [collection], surfaces, {}).items():
            if (module, name) in grants:
                raise ValueError(f"Ambiguous reviewed read grant {module}/{name}")
            grants[module, name] = grant
    roles: dict[tuple[str, str], set[str]] = defaultdict(set)
    for rule in (policy or {}).get("grants") or []:
        module, _ = index.resolve(rule["collection"])
        for name in rule["actions"]:
            roles[module, name].add(rule["role_id"])
    gates: dict[str, str] = {}
    subscription = resolve_subscription_contract(context)
    if subscription and subscription.get("contract_required"):
        approved_gates = approved_subscription_gates(
            subscription, approved_actions=all_module_actions(context), ungated_actions=ungated_module_actions(context),
            approved_workflows=approved_workflow_surface_ids(context),
        ) or {}
        gates = {f"{module}/{action}": gate for module, actions in approved_gates.items()
                 for action, gate in actions.items() if (module, action) in grants}
    placements: dict[tuple[str, str], list[str]] = defaultdict(list)
    allowed: dict[str, set[tuple[str, str]]] = {}
    pages = summary["experience_spec"]["pages"]
    declarative = {page["route"] for page in pages if page.get("ui_surface") == "declarative_page"}
    for page in pages:
        route = page["route"]
        page_roles = set(page.get("roles") or [])
        allowed[route] = {
            pair for pair in grants if page.get("ui_surface") == "declarative_page"
            and (page.get("name") in owner_pages.get(pair[0], set()) or route in owner_pages.get(pair[0], set()))
            and (not roles[pair] or (page_roles and page_roles <= roles[pair]))
        }
        for section in page.get("sections") or []:
            refs = design_page_write_actions({"route": route, "sections": [section]}, form_actions=set(grants))
            # Already-reviewed ActionButton shorthand is a placement hint only.
            # The native operation and collection still come from the reviewed contract.
            if section.get("primitive") == "ActionButton" and not refs:
                try:
                    hint = json.loads(section.get("config_hint") or "{}")
                except (TypeError, ValueError):
                    continue
                source = hint.get("data_source") if isinstance(hint, dict) and set(hint) <= {"label", "data_source"} else None
                if isinstance(source, dict) and set(source) == {"module_id", "action_id"}:
                    refs = [source]
            for ref in refs:
                pair = ref["module_id"], ref["action_id"]
                if all(isinstance(x, str) for x in pair) and pair in grants:
                    placements[pair].append(route)
    result: dict[str, dict[str, ReadGrantAction]] = defaultdict(dict)
    for (module, name), routes in placements.items():
        grant = grants[module, name]
        for route in routes:
            if route not in declarative:
                continue
            if (module, name) not in allowed[route]:
                raise ValueError(f"{module}/{name}: reviewed sharing placement conflicts with page ownership or roles on {route!r}")
            result[route][f"{module}/{name}"] = grant
            if not grant.assign or len(routes) != 1:
                continue
            for pair, other in grants.items():
                if (pair[0] == module and other.collection == grant.collection and not other.assign
                        and pair not in placements and pair in allowed[route] and f"{module}/{other.name}" not in gates):
                    result[route][f"{module}/{other.name}"] = other
    return ReviewedPageReadGrants(frozenset(f"{module}/{name}" for module, name in grants), dict(result), gates)


def _page_role_meta(page: dict[str, Any], *, declarative: bool) -> dict[str, Any]:
    meta = page.get("meta") or {}
    if not isinstance(meta, dict):
        raise ValueError("Page role metadata must be an object")
    aliases = {"roles", "requiredRole"} & meta.keys()
    aliases |= ({"requiredRole", "requiresRole"} if declarative else {"roles", "requiredRole", "requiresRole"}) & page.keys()
    if aliases:
        raise ValueError(f"Page role metadata must use canonical meta.requiresRole, not {sorted(aliases)}")
    return meta


def validate_page_role_preservation(
    pages: list[dict[str, Any]], context: Any, *,
    custom_routes: list[dict[str, Any]] | None = None, require_complete: bool = False,
) -> dict[str, list[str] | None] | None:
    """Compare generated page gates and return their exact reviewed authority."""
    approved = resolve_design_page_roles(context)
    if approved is None:
        return None  # Standalone authored apps do not claim Factory design approval.
    seen: set[str] = set()
    for page in pages:
        route, roles = page.get("route"), page.get("roles")
        meta = _page_role_meta(page, declarative=True)
        override = meta.get("requiresRole")
        if route not in approved:
            raise ValueError(f"Page {route!r} has no reviewed page in ExperienceSpec")
        seen.add(route)
        candidate = sorted(roles) if isinstance(roles, list) and all(isinstance(role, str) for role in roles) else roles
        if candidate != approved[route]:
            raise ValueError(f"Page {route!r} must preserve reviewed roles {approved[route]!r}; received {roles!r}")
        if override is not None and [override] != approved[route]:
            raise ValueError(f"Page {route!r} requiresRole overrides its reviewed roles")
    for entry in custom_routes or []:
        route = entry.get("path")
        role = _page_role_meta(entry, declarative=False).get("requiresRole")
        if route not in approved:
            raise ValueError(f"Custom page {route!r} has no reviewed page in ExperienceSpec")
        seen.add(route)
        roles = approved[route]
        if roles and len(set(roles)) > 1:
            raise ValueError(f"Custom page {route!r} cannot project multiple roles through requiresRole")
        expected = roles[0] if roles else None
        if role != expected:
            raise ValueError(f"Custom page {route!r} must preserve reviewed requiresRole {expected!r}; received {role!r}")
    if require_complete and set(approved) - seen:
        raise ValueError(f"Reviewed page role restrictions are missing routes {sorted(set(approved) - seen)}")
    return approved
