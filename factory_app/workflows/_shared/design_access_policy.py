"""Project reviewed DesignDocs grants into Factory context and prompts."""

from __future__ import annotations

import json
from typing import Any

from factory_app.workflows._shared.hook_utils import update_agent_section
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.code_files import app_has_no_sign_in
from mozaiksai.core.workflow.generator_support.design_access_policy import (
    resolve_design_access_policy,
    resolve_design_role_projection,
    resolve_reviewed_pack_selection,
)

_SIGN_IN_HEADER = "[APP SIGN-IN]"


async def hydrate_design_access_policy(context_variables: Any = None) -> dict[str, Any]:
    policy = resolve_design_access_policy(context_variables)
    context_variables.set("access_policy", policy)
    return {"status": "loaded", "role_count": len(policy["roles"]) if policy else 0}


def inject_design_access_policy(agent: Any, messages: list[dict[str, Any]]) -> None:
    policy, roles = resolve_design_role_projection(agent.context_variables)
    update_agent_section(
        agent, "[APP ROLE ACCESS]",
        "The reviewed DesignDocs access_policy below is the only source of generated role grants. "
        "Code derives module permission ids and config/auth.yaml. Preserve these roles in the app plan; "
        "do not invent grants, broaden them, or write auth.yaml. Record ownership still applies.\n"
        + json.dumps(policy, ensure_ascii=False, sort_keys=True)
        + "\nCode-derived authorization.roles (reference only; do not edit grants):\n"
        + json.dumps(roles, ensure_ascii=False, sort_keys=True),
    )


def app_has_no_sign_in_for_context(context: Any) -> bool:
    """Whether the reviewed inputs certainly give the app no sign-in, for prompt guidance only.

    It reads what the auth scaffold reads (the plan's strategy, roles and
    auth_mode, owned collections and reviewed roles). A reviewed reusable pack
    may contribute owner-scoped collections, and an unresolved design review
    proves nothing, so either one means "not certain" and no hint is given.
    """
    try:
        policy = resolve_design_access_policy(context)
        if resolve_reviewed_pack_selection(context):
            return False
    except ValueError:
        return False
    return app_has_no_sign_in(detach(context.get("app_build_plan")), detach(context.get("data_contract")), policy)


def inject_app_sign_in(agent: Any, messages: list[dict[str, Any]]) -> None:
    """Tell the module contract author up front when the app has no sign-in (live runs 21-28a, F18)."""
    if app_has_no_sign_in_for_context(agent.context_variables):
        update_agent_section(
            agent, _SIGN_IN_HEADER,
            "This app has no sign-in: every visitor uses it as the anonymous user. Leave api_surface null "
            "on canonical create, update and delete actions; anonymous visitors already reach them. "
            "api_surface public or public_readonly on a canonical write is refused.",
        )
