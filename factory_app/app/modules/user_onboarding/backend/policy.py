"""Scoping helpers for the user_onboarding module."""
from __future__ import annotations

from pathlib import Path

from mozaiksai.core.auth.dependencies import UserPrincipal
from mozaiksai.resources import resolve_factory_app_root


def actor_id(ctx) -> str:
    uid = getattr(ctx, "user_id", None)
    if not uid:
        raise PermissionError("Unauthenticated")
    return str(uid)


def factory_onboarding_scope(
    *, principal, module_name, action_name, requested_scope,
    request=None, default_permissions=None, **_,
):
    """Grant only the canonical Factory app's authenticated self actions.

    Mounted defaults and copied workspace modules retain their host's policy.
    This early scope hook leaves subsequent deployer narrowing authoritative.
    """
    permission = {
        "get_onboarding_status": "onboarding.read",
        "complete_step": "onboarding.manage",
        "dismiss_onboarding": "onboarding.manage",
    }.get(action_name)
    if module_name != "user_onboarding" or permission is None:
        return None

    state = getattr(getattr(request, "app", None), "state", None)
    loaded_root = getattr(state, "loaded_app_root", None)
    factory_root = resolve_factory_app_root()
    if (
        factory_root is None
        or not isinstance(loaded_root, Path)
        or loaded_root.resolve() != (factory_root / "app").resolve()
    ):
        return None
    if not isinstance(principal, UserPrincipal) or not principal.is_authenticated:
        return None

    app_id = getattr(state, "loaded_app_id", None)
    if (
        not isinstance(app_id, str) or not app_id.strip()
        or not principal.user_id
        or requested_scope.get("user_id") != principal.user_id
        or requested_scope.get("app_id") != app_id
        or (principal.app_id and principal.app_id != app_id)
    ):
        raise PermissionError("Factory onboarding requires authenticated self scope")
    return {"permissions": list(dict.fromkeys([*(default_permissions or []), permission]))}
