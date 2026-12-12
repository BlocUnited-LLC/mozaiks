"""
Hook: Inject Domain Catalog Context

Fires as prompt middleware functions on AppPlanAgent and ConfigMiddlewareAgent.

AppPlanAgent hook  — inject_domain_catalog_context
  Reads the factory build-context domain catalog, scores domains
  against the current app concept, and injects a compact [DOMAIN CATALOG CONTEXT]
  block into the agent system message. This gives AppPlanAgent realistic module
    and domain priors without dumping the entire catalog.

    The catalog now focuses on likely modules and recommended module archetypes.
    File families and implementation defaults live in separate prompt-time
    artifacts (`file_contracts.yaml` and `module_archetypes.yaml`).

  The catalog is advisory. AppPlanAgent must still reason about what the specific
  app actually needs — the catalog provides examples and suggests which files belong
  in which modules, not a mandatory file list.

ConfigMiddlewareAgent hook — inject_module_file_manifest_guard
  Reads current_build_task from context variables. If the task is a module_contract,
  inspects owned_paths to derive the allowed YAML boundary for this module and
  injects a [MODULE FILE MANIFEST GUARD] block that keeps module.yaml mandatory while
  requiring optional companions to come from populated typed fields and approved
  feature scope — never from raw code_files or empty placeholders.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from factory_app.workflows._shared.hook_utils import (
    load_catalog,
    update_agent_section,
    workflow_context_path,
)
from factory_app.workflows._shared.workflow_integration import workflow_binding_assignments
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.code_files import _MODULE_CONTRACT_OUTPUT_PATHS
from mozaiksai.core.workflow.generator_support.module_account_data import owns_per_user_collections

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DOMAIN_CONTEXT_HEADER = "[DOMAIN CATALOG CONTEXT]"
_MANIFEST_GUARD_HEADER = "[MODULE FILE MANIFEST GUARD]"

# YAML files that constitute the full module contract set.
_ALL_MODULE_YAML_FILES = {Path(path).name for path in _MODULE_CONTRACT_OUTPUT_PATHS.values()}

# Context variable keys AppPlanAgent uses as concept signals.
_CONCEPT_SIGNAL_KEYS = (
    "concept_overview",
    "concept_blueprint",
    "design_surface_map",
    "refinement_request",
)

# Number of top domains to inject into the agent system message.
_TOP_N_DOMAINS = 4

# Maximum number of modules to show per domain in the injected block.
_MAX_MODULES_PER_DOMAIN = 5

# ---------------------------------------------------------------------------
# Shared utilities
# ---------------------------------------------------------------------------

def _collect_concept_text(context_variables: Any, messages: list[dict[str, Any]]) -> str:
    """Collect all available concept signal text for domain scoring."""
    parts: list[str] = []

    for key in _CONCEPT_SIGNAL_KEYS:
        # Live containers freeze reads; a mapping proxy matched neither branch below.
        val = detach(context_variables.get(key))
        if val:
            if isinstance(val, dict):
                parts.append(str(val))
            elif isinstance(val, str):
                parts.append(val)

    # Include the last few user-role messages as additional signal.
    recent_user_msgs = [
        m.get("content", "") or ""
        for m in messages
        if isinstance(m, dict) and m.get("role") == "user"
    ][-4:]
    parts.extend(recent_user_msgs)

    return " ".join(parts).lower()


def _score_domain(domain_key: str, domain_data: dict[str, Any], concept_text: str) -> int:
    """Score a domain against concept text. Higher = better match."""
    score = 0
    domain_key_norm = domain_key.replace("_", " ")

    # Domain key itself appears in concept text.
    if domain_key_norm in concept_text:
        score += 10

    # Domain description word overlap.
    description = (domain_data.get("description") or "").lower()
    for word in description.split():
        if len(word) > 4 and word in concept_text:
            score += 1

    # common_app_types matches.
    for app_type in domain_data.get("common_app_types") or []:
        if app_type.lower() in concept_text:
            score += 5

    # Module name hits.
    for module_key in (domain_data.get("modules") or {}).keys():
        module_norm = module_key.replace("_", " ")
        if module_norm in concept_text:
            score += 3

    return score


def _select_top_domains(
    catalog: dict[str, Any],
    concept_text: str,
) -> list[tuple[str, dict[str, Any]]]:
    """Return the top N domains sorted by score descending."""
    domains: dict[str, Any] = catalog.get("domains") or {}
    scored = [
        (key, data, _score_domain(key, data, concept_text))
        for key, data in domains.items()
        if isinstance(data, dict)
    ]
    scored.sort(key=lambda t: t[2], reverse=True)
    return [(key, data) for key, data, score in scored[:_TOP_N_DOMAINS] if score > 0]


# ---------------------------------------------------------------------------
# Content builders
# ---------------------------------------------------------------------------

def _format_global_base(catalog: dict[str, Any]) -> str:
    """Format the global_base module list as a compact bullet summary."""
    global_base = catalog.get("global_base") or {}
    modules = global_base.get("modules") or {}
    if not modules:
        return ""

    lines = ["Global base modules (common across most apps — include only what this app needs):"]
    for mod_key, mod_data in modules.items():
        desc = (mod_data.get("description") or "").split(".")[0]
        lines.append(f"  - {mod_key}: {desc}")
    return "\n".join(lines)


def _format_domain_excerpt(domain_key: str, domain_data: dict[str, Any]) -> str:
    """Format a compact planning excerpt for one matched domain."""
    description = domain_data.get("description") or ""
    modules: dict[str, Any] = domain_data.get("modules") or {}
    common_app_types = [str(item) for item in domain_data.get("common_app_types") or [] if str(item).strip()]
    capability_packs = [str(p) for p in domain_data.get("capability_packs") or [] if str(p).strip()]

    lines = [f"Domain: {domain_key} — {description}"]
    if common_app_types:
        lines.append(f"  common_app_types: {', '.join(common_app_types[:4])}")
    if capability_packs:
        lines.append(f"  capability hints: {', '.join(capability_packs)}")
    for i, (mod_key, mod_data) in enumerate(modules.items()):
        if i >= _MAX_MODULES_PER_DOMAIN:
            remaining = len(modules) - _MAX_MODULES_PER_DOMAIN
            lines.append(f"    ... and {remaining} more modules")
            break
        mod_desc = (mod_data.get("description") or "").split(".")[0]
        recommended_type = str(mod_data.get("recommended_module_type") or "standard").strip()
        lines.append(f"  {mod_key} [{recommended_type}]: {mod_desc}")
    return "\n".join(lines)


def _build_app_plan_body(
    catalog: dict[str, Any],
    top_domains: list[tuple[str, dict[str, Any]]],
    all_domain_keys: list[str],
) -> str:
    """Build the full body text for the AppPlanAgent system message injection."""
    parts: list[str] = []

    global_base_text = _format_global_base(catalog)
    if global_base_text:
        parts.append(global_base_text)

    parts.append(
        f"Available domain keys ({len(all_domain_keys)} total): "
        + ", ".join(all_domain_keys)
    )

    parts.append(
        f"Top {len(top_domains)} matching domain(s) with module and archetype priors:"
    )
    for domain_key, domain_data in top_domains:
        parts.append(_format_domain_excerpt(domain_key, domain_data))

    parts.append(
        "\n".join([
            "Rules (catalog is advisory — not a mandatory module list):",
            "  - Use these domains as a starting point; adapt to what this specific app needs.",
            "  - Use the owner-reviewed pack selection for reusable files. A new pack or provider needs DesignDocs review.",
            "  - Treat recommended_module_type as a planning prior, not runtime truth.",
            "  - Use the injected [FILE CONTRACTS CONTEXT] for task ownership and allowed file families.",
            "  - Use the injected [MODULE ARCHETYPES CONTEXT] for backend archetype conventions only; do not emit module.type.",
            "  - Do NOT include all six YAML files by default for every module.",
            "  - Include module.yaml always.",
            "  - Include events.yaml only if the module publishes domain events.",
            "  - Include reactions.yaml only if approved scope declares an incoming, self, platform, or workflow-triggered reaction.",
            "  - Include notifications.yaml only if module events should trigger user notifications.",
            "  - Include settings.yaml only if the module has configurable behavior or feature flags.",
            "  - Include admin.yaml only if the module needs admin or backoffice panels.",
            "  - Do not include channels.yaml; messaging metadata belongs in canonical contracts and backend policy helpers.",
            "  - Omit any file that would contain only an empty array or null object.",
            "  - You may combine modules from multiple domains or global_base as the app requires.",
        ])
    )

    return "\n\n".join(parts)


def _build_manifest_guard_body(
    module_id: str,
    declared_yaml_files: set[str],
    owned_paths: list[str],
) -> str:
    """Build the ConfigMiddlewareAgent guard block body.

    Owned companion paths are listed with the typed field that produces each,
    so ownership never reads as an instruction to write the file itself: a raw
    companion in code_files is removed by code_files extraction.
    """
    declared_sorted = sorted(declared_yaml_files)
    omitted = sorted(_ALL_MODULE_YAML_FILES - declared_yaml_files)

    def relative(filename: str) -> str:
        return filename if filename in {"module.yaml", "runtime_extensions.yaml"} else f"contracts/{filename}"

    def typed_field(filename: str) -> str:
        field = f"{Path(filename).stem}_yaml"
        if field not in _MODULE_CONTRACT_OUTPUT_PATHS:
            return "no module_contract field (not a module contract file)"
        return f"module_contract.{field}"

    lines = [
        f"Module: {module_id}",
        "Allowed YAML files for this module, each produced only by the typed field shown "
        "(module.yaml is mandatory; optional files require populated typed fields and approved scope):",
    ]
    for f in declared_sorted:
        suffix = "" if f == "module.yaml" else ", optional - null emits no file"
        lines.append(f"  - modules/{module_id}/{relative(f)}  ← {typed_field(f)}{suffix}")

    if omitted:
        lines.append("Files NOT declared for this module (do NOT generate):")
        for f in omitted:
            lines.append(f"  - modules/{module_id}/{relative(f)}  ← omit; leave {typed_field(f)} null")

    lines += [
        "",
        "HARD CONSTRAINTS:",
        "  1. Generate module.yaml through module_contract.module_yaml. Optional files listed above are an ownership boundary, not a requirement to invent content.",
        "  2. Companion contracts (events, reactions, notifications, settings, admin, profile, relationships, runtime_extensions) are emitted ONLY through their typed module_contract.<name>_yaml fields. Code serializes each populated typed module_contract field to its file; populate one only when approved feature scope requires it.",
        "  3. Leave module_contract.<name>_yaml null when the module declares none of that contract. A null field emits no file.",
        "  4. Never write a companion contract as a raw code_files entry. Code removes an empty raw companion whose typed field is null, rejects one that carries content (put that content in the typed field), and overwrites one whose typed field is set; raw files cannot substitute for typed manifests.",
        "  5. Leave events_yaml null if the module publishes no events.",
        "  6. Leave reactions_yaml null if approved scope declares no incoming, self, platform, or workflow-triggered reaction.",
        "     A reaction matches its declared event type. When the design requires a condition, use the reviewed event that represents it.",
        "  7. Leave notifications_yaml null if no events warrant user notifications.",
        "  8. Leave settings_yaml null if the module has no configurable behavior.",
        "  9. Leave admin_yaml null if the module needs no admin panels.",
        "  10. Do NOT emit channels.yaml.",
        "  11. Leave a typed field null rather than populating it with only empty arrays or null objects.",
        "  12. fixtures_yaml is optional test input, not product scope. Supply it for an authored read whose declared inputs reject the observer defaults (get: id string; list: empty object), or approved business prerequisites that schema-only inputs cannot satisfy. Use actual dependency contracts; never guess record IDs, relax validation or add runtime policy.",
    ]

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public hook functions
# ---------------------------------------------------------------------------

def inject_domain_catalog_context(agent: Any, messages: list[dict[str, Any]]) -> None:
    """
    prompt middleware function for AppPlanAgent.

    Reads domain_catalogs.yaml, scores domains against the current concept,
    and injects a compact [DOMAIN CATALOG CONTEXT] block into the agent system
    message. The catalog is advisory context — not a mandatory file contract.
    """
    agent_name = getattr(agent, "name", "")
    if agent_name != "AppPlanAgent":
        return

    try:
        catalog = load_catalog(workflow_context_path("AppGenerator", "domain_catalogs.yaml"))
        if not catalog:
            return

        context_variables: dict[str, Any] = getattr(agent, "context_variables", {}) or {}
        concept_text = _collect_concept_text(context_variables, messages)

        all_domain_keys = sorted((catalog.get("domains") or {}).keys())
        top_domains = _select_top_domains(catalog, concept_text)

        body = _build_app_plan_body(catalog, top_domains, all_domain_keys)
        update_agent_section(agent, _DOMAIN_CONTEXT_HEADER, body)

        logger.info(
            "[%s] Injected domain catalog context (top domains: %s)",
            agent_name,
            ", ".join(k for k, _ in top_domains),
        )

    except Exception as exc:
        logger.error("[%s] Failed to inject domain catalog context: %s", agent_name, exc)


def inject_module_file_manifest_guard(agent: Any, messages: list[dict[str, Any]]) -> None:
    """
    prompt middleware function for ConfigMiddlewareAgent.

    Reads current_build_task from context variables. If this is a module_contract
    task, derives the declared YAML files from owned_paths and injects a
    [MODULE FILE MANIFEST GUARD] block instructing the agent to generate only
    those files — not the full companion set.

    Exits silently if task_type is not module_contract or context is unavailable.
    """
    agent_name = getattr(agent, "name", "")
    if agent_name != "ConfigMiddlewareAgent":
        return

    try:
        context_variables: dict[str, Any] = getattr(agent, "context_variables", {}) or {}

        current_build_task: dict[str, Any] = context_variables.get("current_build_task") or {}
        if not current_build_task:
            return

        task_type: str = (
            current_build_task.get("task_type")
            or current_build_task.get("current_build_task_type")
            or context_variables.get("current_build_task_type")
            or ""
        )
        if task_type != "module_contract":
            return

        module_id: str = current_build_task.get("capability_pack_id") or ""
        owned_paths: list[str] = current_build_task.get("owned_paths") or []

        # Derive which YAML files are declared from owned_paths.
        declared_yaml_files: set[str] = set()
        for path in owned_paths:
            filename = Path(path).name
            if filename in _ALL_MODULE_YAML_FILES:
                declared_yaml_files.add(filename)

        # module.yaml is always required — ensure it's present.
        declared_yaml_files.add("module.yaml")

        # If file_manifest is explicitly set on the task, honour it instead.
        file_manifest: dict[str, Any] = current_build_task.get("file_manifest") or {}
        if file_manifest:
            manifest_yaml = set(file_manifest.get("yaml_files") or [])
            if manifest_yaml:
                declared_yaml_files = manifest_yaml | {"module.yaml"}

        from factory_app.workflows.AppGenerator.tools.task_integrity import task_allowed_paths

        plan = context_variables.get("app_build_plan") or {}
        allowed = task_allowed_paths(current_build_task, plan.get("build_tasks") or [])
        fixture_path = f"modules/{module_id}/{_MODULE_CONTRACT_OUTPUT_PATHS['fixtures_yaml']}"
        if fixture_path in allowed:
            # Test inputs already belong to this task's optional companion lane;
            # omitted file-manifest entries do not forbid mechanically required inputs.
            declared_yaml_files.add("fixtures.yaml")
        reactions_path = f"modules/{module_id}/{_MODULE_CONTRACT_OUTPUT_PATHS['reactions_yaml']}"
        if reactions_path in allowed and module_id in workflow_binding_assignments(context_variables).values():
            # The module assigned a workflow binding routes its trigger events in
            # this companion. Forbidding it here left the binding without its
            # reaction until a repair (mozaiks#1198 run 47).
            declared_yaml_files.add("reactions.yaml")
        body = _build_manifest_guard_body(module_id, declared_yaml_files, owned_paths)
        planned_events = [
            event for event in plan.get("event_flows") or []
            if event.get("producer_pack_id") == module_id
        ]
        if planned_events:
            body += "\nExplicit planned event bindings (preserve these exact names):"
            for event in planned_events:
                body += f"\n  - {event['producing_action']} emits {event['event_type']}"
        for pack in plan.get("capability_packs") or []:
            if pack.get("capability_pack_id") == module_id and "user_data_scope" in pack:
                scope = bool(pack["user_data_scope"])
                body += f"\nPlanned module.user_data_scope MUST be {str(scope).lower()}."
                if scope and owns_per_user_collections(module_id, context_variables.get("data_contract")):
                    body += (
                        " Code renders backend/account_data_handler.py from this module's per_user collections"
                        " (export and delete of the account owner's rows); list it with kind account_data_handler"
                        " in python_stubs and never implement it."
                    )
                elif scope:
                    body += " Declare backend/account_data_handler.py with kind account_data_handler in python_stubs; its implementation belongs in the business_services task output."
        update_agent_section(agent, _MANIFEST_GUARD_HEADER, body)

        logger.info(
            "[%s] Injected module file manifest guard (module=%s, declared=%s)",
            agent_name,
            module_id,
            sorted(declared_yaml_files),
        )

    except Exception as exc:
        logger.error("[%s] Failed to inject module file manifest guard: %s", agent_name, exc)


__all__ = [
    "inject_domain_catalog_context",
    "inject_module_file_manifest_guard",
]



