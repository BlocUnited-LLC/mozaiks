"""App auth intent, effective runtime mode, and public shell safety."""

from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from mozaiksai.core.auth.adapters.base import AuthError
from mozaiksai.core.auth.adapters.registry import reset_auth_adapter
from mozaiksai.core.runtime.app.auth_contract import (
    AppAuthContractError,
    build_app_auth_projection,
    load_app_auth_contract,
    validate_app_auth_contract,
)
from mozaiksai.core.runtime.app.loader import AppLoader, AppLoadError
from mozaiksai.hosts import shell_config

FACTORY_APP = Path(__file__).resolve().parents[1] / "factory_app" / "app"


@pytest.fixture
def auth_document():
    return yaml.safe_load((FACTORY_APP / "config/auth.yaml").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def isolated_auth(monkeypatch):
    for name in tuple(os.environ):
        if name.startswith(("AUTH_", "MOZAIKS_OIDC_", "MOZAIKS_ANDROID_OIDC_", "VITE_OIDC_", "SUPABASE_", "KEYCLOAK_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("ENV", "test")
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    reset_auth_adapter()
    yield
    reset_auth_adapter()


def write_app(root, document=None, *, required=True):
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.json").write_text(json.dumps({"appName": "Auth proof", "authRequired": required}), encoding="utf-8")
    if document is not None:
        (root / "config").mkdir(exist_ok=True)
        (root / "config/auth.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")


def test_factory_declares_oidc_without_weakening_app_intent(auth_document):
    manifest = json.loads((FACTORY_APP / "app.json").read_text(encoding="utf-8"))
    contract = load_app_auth_contract(FACTORY_APP, auth_required=manifest["authRequired"])
    assert manifest["authRequired"] is True
    assert contract.auth_required is True
    assert contract.strategy == "oidc"
    assert contract.routes.post_login_default == "/apps"
    assert validate_app_auth_contract(auth_document) == contract


@pytest.mark.parametrize("change", [
    {"strategy": "public"},
    {"auth_required": False},
    {"auth_required": 1},
    {"signup_enabled": "false"},
    {"mode": "direct_provider_sdk"},
    {"client_secret": "unpublishable-value"},
    {"frontend": {"adapter": "oidc_pkce", "authority_env": "OPENAI_API_KEY"}},
    {"routes": {"login": "//foreign.invalid", "callback": "/callback", "logout": "/", "post_login_default": "/"}},
    {"identity_providers": [{"id": "broker", "label": "https://provider.invalid"}]},
    {"login_methods": [{"id": "broker", "kind": "oidc_redirect", "label": "Sign in", "provider_id": "undeclared"}]},
])
def test_invalid_declarations_fail_without_echoing_values(auth_document, change):
    document = {**auth_document, **change}
    with pytest.raises(AppAuthContractError) as caught:
        validate_app_auth_contract(document)
    assert "unpublishable-value" not in str(caught.value)
    assert "https://provider.invalid" not in str(caught.value)


@pytest.mark.asyncio
async def test_loader_requires_declared_auth_contract(tmp_path):
    write_app(tmp_path)
    with pytest.raises(AppLoadError, match="requires config/auth.yaml"):
        await AppLoader.load(str(tmp_path))


@pytest.mark.asyncio
async def test_loader_exposes_validated_contract(tmp_path, auth_document):
    write_app(tmp_path, auth_document)
    loaded = await AppLoader.load(str(tmp_path))
    assert loaded.auth_contract == validate_app_auth_contract(auth_document)


@pytest.mark.asyncio
async def test_loader_rejects_present_invalid_contract_for_public_app(tmp_path, auth_document):
    document = deepcopy(auth_document)
    document["runtime"]["enabled_env"] = "CUSTOM_AUTH_BYPASS"
    write_app(tmp_path, document, required=False)
    with pytest.raises(AppLoadError, match="runtime.enabled_env"):
        await AppLoader.load(str(tmp_path))


def test_public_app_can_omit_auth_contract(tmp_path):
    write_app(tmp_path, required=False)
    assert load_app_auth_contract(tmp_path) is None


@pytest.mark.parametrize("route", ["//foreign.invalid", "/%2fforeign.invalid", "/%5cforeign.invalid", "/a/%2e%2e/login", "/log in", "/login%0d%0aLocation:evil", "login", "%2flogin"])
def test_auth_routes_reject_unsafe_redirect_paths(auth_document, route):
    auth_document["routes"]["login"] = route
    with pytest.raises(AppAuthContractError, match="app-local route"):
        validate_app_auth_contract(auth_document)


def test_app_owned_login_visual_reference_remains_declared_intent(auth_document):
    auth_document["customization"]["login_theme_source"] = "app/ui/pages/custom/LoginPage.jsx"
    contract = validate_app_auth_contract(auth_document)
    assert contract.customization.login_theme_source == "app/ui/pages/custom/LoginPage.jsx"


@pytest.mark.parametrize("reference", ["../LoginPage.jsx", "%2e%2e/LoginPage.jsx", "/absolute/LoginPage.jsx", "C:/LoginPage.jsx", "ui\\LoginPage.jsx", "https://foreign.invalid/LoginPage.jsx"])
def test_login_visual_reference_cannot_escape_app(auth_document, reference):
    auth_document["customization"]["login_theme_source"] = reference
    with pytest.raises(AppAuthContractError, match="relative visual reference"):
        validate_app_auth_contract(auth_document)


def test_auth_loader_sanitizes_invalid_encoding(tmp_path):
    write_app(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/auth.yaml").write_bytes(b"private-input-\xff")
    with pytest.raises(AppAuthContractError, match="valid YAML") as caught:
        load_app_auth_contract(tmp_path, auth_required=True)
    assert "private-input" not in str(caught.value)


@pytest.mark.asyncio
async def test_explicit_local_mode_uses_runtime_identity_without_token(monkeypatch, auth_document):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("AUTH_ANON_USER_ID", "local-operator")
    monkeypatch.setenv("AUTH_ANON_ROLES", "developer")
    projection = await build_app_auth_projection(validate_app_auth_contract(auth_document))
    assert projection["contract"]["auth_required"] is True
    assert projection["required"] is True
    runtime = projection["runtime"]
    assert runtime["enabled"] is False
    assert runtime["provider"] == "none"
    assert runtime["local_development"] is True
    assert runtime["user"]["id"] == "local-operator"
    assert runtime["user"]["roles"] == ["developer"]
    assert "token" not in json.dumps(runtime)


@pytest.mark.asyncio
async def test_implicit_demo_default_does_not_grant_frontend_local_mode(auth_document):
    projection = await build_app_auth_projection(validate_app_auth_contract(auth_document))
    assert projection["runtime"] == {"enabled": False, "provider": "none", "local_development": False, "user": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_public_app_projects_explicit_anonymous_intent_without_changing_runtime_auth(monkeypatch, enabled):
    if enabled:
        monkeypatch.setenv("ENV", "production")
        monkeypatch.setenv("AUTH_ENABLED", "true")
        monkeypatch.setenv("AUTH_PROVIDER", "jwt")
        monkeypatch.setenv("AUTH_AUDIENCE", "test-api")
        monkeypatch.setenv("AUTH_ISSUER", "https://backend-issuer.invalid")
        monkeypatch.setenv("AUTH_JWKS_URL", "https://backend-issuer.invalid/jwks")
    projection = await build_app_auth_projection(None)
    assert projection["required"] is False
    assert projection["contract"] is None and projection["frontend"] is None
    assert projection["runtime"]["enabled"] is enabled
    assert projection["runtime"]["local_development"] is False
    assert projection["runtime"]["user"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", ["staging", "production", "preview-eu"])
async def test_deployed_disable_still_fails_closed(monkeypatch, auth_document, environment):
    monkeypatch.setenv("ENV", environment)
    monkeypatch.setenv("AUTH_ENABLED", "false")
    with pytest.raises(AuthError, match="not permitted"):
        await build_app_auth_projection(validate_app_auth_contract(auth_document))


@pytest.mark.asyncio
async def test_public_projection_exposes_only_declared_browser_config(monkeypatch, auth_document):
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PROVIDER", "jwt")
    monkeypatch.setenv("AUTH_AUDIENCE", "test-api")
    monkeypatch.setenv("AUTH_ISSUER", "https://backend-issuer.invalid")
    monkeypatch.setenv("AUTH_JWKS_URL", "https://backend-issuer.invalid/jwks")
    monkeypatch.setenv("VITE_OIDC_AUTHORITY", "https://browser-issuer.invalid")
    monkeypatch.setenv("VITE_OIDC_CLIENT_ID", "factory-browser")
    monkeypatch.setenv("OPENAI_API_KEY", "must-stay-private-model-key")
    monkeypatch.setenv("AUTH_CLIENT_SECRET", "must-stay-private-client-secret")
    projection = await build_app_auth_projection(validate_app_auth_contract(auth_document))
    assert projection["runtime"] == {"enabled": True, "provider": "jwt", "local_development": False, "user": None}
    assert projection["frontend"] == {
        "authority": "https://browser-issuer.invalid", "discovery_url": "", "client_id": "factory-browser",
        "redirect_uri": "", "scope": "",
    }
    serialized = json.dumps(projection)
    assert "must-stay-private" not in serialized
    assert "backend-issuer.invalid" not in serialized


@pytest.mark.asyncio
async def test_android_profile_preserves_browser_and_runtime_authority(monkeypatch, auth_document):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PROVIDER", "jwt")
    monkeypatch.setenv("AUTH_AUDIENCE", "shared-api")
    monkeypatch.setenv("AUTH_ISSUER", "https://issuer.example")
    monkeypatch.setenv("AUTH_JWKS_URL", "https://issuer.example/jwks")
    monkeypatch.setenv("VITE_OIDC_CLIENT_ID", "browser")
    monkeypatch.setenv("VITE_OIDC_REDIRECT_URI", "https://app.example/auth/callback")
    contract = validate_app_auth_contract(auth_document)
    browser = await build_app_auth_projection(contract)
    monkeypatch.setenv("MOZAIKS_ANDROID_OIDC_CLIENT_ID", "android")
    partial = await build_app_auth_projection(contract)
    assert partial == browser
    monkeypatch.setenv("MOZAIKS_ANDROID_OIDC_REDIRECT_URI", "org.example.app:/auth/callback")
    both = await build_app_auth_projection(contract)
    assert both["frontend"].pop("android") == {
        "client_id": "android", "redirect_uri": "org.example.app:/auth/callback",
    }
    assert both == browser
    monkeypatch.delenv("MOZAIKS_ANDROID_OIDC_CLIENT_ID")
    assert await build_app_auth_projection(contract) == browser


def test_android_profile_handles_are_closed_and_names_only(auth_document):
    contract = validate_app_auth_contract(auth_document)
    assert contract.frontend.android.model_dump() == {
        "client_id_env": "MOZAIKS_ANDROID_OIDC_CLIENT_ID",
        "redirect_uri_env": "MOZAIKS_ANDROID_OIDC_REDIRECT_URI",
    }
    for android in ({"client_id": "raw-value"}, {"client_id_env": "CLIENT_SECRET"}, {"provider": "custom"}):
        auth_document["frontend"]["android"] = android
        with pytest.raises(AppAuthContractError):
            validate_app_auth_contract(auth_document)


@pytest.mark.asyncio
async def test_missing_browser_env_never_disables_backend_auth(monkeypatch, auth_document):
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PROVIDER", "jwt")
    monkeypatch.setenv("AUTH_AUDIENCE", "test-api")
    monkeypatch.setenv("AUTH_ISSUER", "https://backend-issuer.invalid")
    monkeypatch.setenv("AUTH_JWKS_URL", "https://backend-issuer.invalid/jwks")
    contract = validate_app_auth_contract(auth_document)
    projection = await build_app_auth_projection(contract)
    assert projection["frontend"] == dict.fromkeys(
        ("authority", "discovery_url", "client_id", "redirect_uri", "scope"), ""
    )
    assert projection["contract"]["frontend"]["default_scopes"] == ["openid", "profile", "email"]
    assert projection["runtime"] == {"enabled": True, "provider": "jwt", "local_development": False, "user": None}
    monkeypatch.setenv("VITE_OIDC_SCOPE", "openid profile email project:read")
    configured = await build_app_auth_projection(contract)
    assert configured["frontend"]["scope"] == "openid profile email project:read"
    assert configured["runtime"] == projection["runtime"]


@pytest.mark.asyncio
async def test_shell_projects_auth_contract_and_effective_local_mode(monkeypatch):

    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.delenv("MOZAIKS_DEFAULT_USER_ID", raising=False)
    monkeypatch.setattr(shell_config, "resolve_app_root", lambda: FACTORY_APP)
    result = await shell_config.build_shell_config(surface="studio")
    assert result["auth"]["contract"]["routes"]["post_login_default"] == "/apps"
    assert result["auth"]["runtime"]["local_development"] is True
    # The shared development identity is projected as the user Studio records belong to.
    assert result["auth"]["runtime"]["user"]["id"] == "demo-user"


PUBLIC_PROFILE_ROUTE = "/u/:username"


def enable_runtime_auth(monkeypatch):
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_PROVIDER", "jwt")
    monkeypatch.setenv("AUTH_AUDIENCE", "test-api")
    monkeypatch.setenv("AUTH_ISSUER", "https://backend-issuer.invalid")
    monkeypatch.setenv("AUTH_JWKS_URL", "https://backend-issuer.invalid/jwks")


def shell_root(kind, tmp_path):
    """A freshly scaffolded public workspace, or Studio, whose manifest declares the public profile."""
    if kind == "studio":
        return FACTORY_APP, "studio"
    write_app(tmp_path / "app", required=False)
    return tmp_path / "app", "platform"


def navigation_targets(shell):
    """Everything the shell can render as an entry: all composed config except the route table."""
    return json.dumps({key: value for key, value in shell.items() if key != "pages"})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["workspace", "studio"])
async def test_public_profile_route_is_not_registered_without_sign_in(monkeypatch, tmp_path, kind):
    root, surface = shell_root(kind, tmp_path)
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setattr(shell_config, "resolve_app_root", lambda: root)
    shell = await shell_config.build_shell_config(surface=surface)
    paths = [page["path"] for page in shell["pages"]]
    assert shell["auth"]["runtime"]["enabled"] is False
    assert PUBLIC_PROFILE_ROUTE not in paths
    # /me stays routable so a typed or bookmarked visit says sign-in is not enabled.
    assert "/me" in paths
    assert "/u/" not in navigation_targets(shell)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["workspace", "studio"])
async def test_public_profile_route_is_a_deep_link_only_with_sign_in(monkeypatch, tmp_path, kind):
    root, surface = shell_root(kind, tmp_path)
    enable_runtime_auth(monkeypatch)
    monkeypatch.setattr(shell_config, "resolve_app_root", lambda: root)
    shell = await shell_config.build_shell_config(surface=surface)
    pages = {page["path"]: page for page in shell["pages"]}
    assert shell["auth"]["runtime"]["enabled"] is True
    assert pages[PUBLIC_PROFILE_ROUTE]["component"] == "ProfilePage"
    assert pages[PUBLIC_PROFILE_ROUTE]["meta"]["requiresAuth"] is True
    assert pages[PUBLIC_PROFILE_ROUTE]["meta"]["navigation"]["include"] is False
    assert "/u/" not in navigation_targets(shell)


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [
    {},
    {"navigation": {"label": "People"}},
    {"navigation": {"include": True, "scope": "profile"}},
    {"shell_item": {"id": "people", "label": "People", "path": PUBLIC_PROFILE_ROUTE}},
], ids=["automatic", "page-navigation", "profile-scope", "navigation-item"])
async def test_app_declared_public_profile_is_never_a_navigation_entry(monkeypatch, tmp_path, declared):
    root = tmp_path / "app"
    write_app(root, required=False)
    (root / "config").mkdir()
    navigation = {"policy": {"autoFromPages": True}, "items": [declared["shell_item"]] if "shell_item" in declared else []}
    (root / "config/shell.json").write_text(json.dumps({"navigation": navigation}), encoding="utf-8")
    profile_page = {"id": "public-profile", "label": "Profile", "path": PUBLIC_PROFILE_ROUTE, "component": "ProfilePage"}
    if "navigation" in declared:
        profile_page["navigation"] = declared["navigation"]
    (root / "ui").mkdir()
    (root / "ui/route_manifest.json").write_text(json.dumps({"pages": [
        {"id": "members", "label": "Members", "path": "/members", "component": "SchemaPage", "schema": "members"},
        profile_page,
    ]}), encoding="utf-8")
    enable_runtime_auth(monkeypatch)
    monkeypatch.setattr(shell_config, "resolve_app_root", lambda: root)
    shell = await shell_config.build_shell_config(surface="platform")
    assert PUBLIC_PROFILE_ROUTE in [page["path"] for page in shell["pages"]]
    item_paths = [item.get("path") for item in shell["navigation"]["items"]]
    # Automatic navigation is on: an ordinary page becomes an entry, the profile template never does.
    assert "/members" in item_paths
    assert PUBLIC_PROFILE_ROUTE not in item_paths
    assert "/u/" not in navigation_targets(shell)


@pytest.mark.parametrize("mode,signup", [("public_self_signup", True), ("private_workspace", False)])
def test_auth_scaffold_uses_approved_access_mode_and_retains_explicit_revision(mode, signup):
    from factory_app.workflows.AppGenerator.tools.render_auth_scaffold import (
        materialize_auth_scaffold,
    )
    files = {"app.json": json.dumps({"appName": "App", "authRequired": True, "startup": {"landing_spot": "/home"}})}
    rendered = materialize_auth_scaffold(files, auth_mode=mode)
    config = yaml.safe_load(rendered["config/auth.yaml"])
    assert config["mode"] == mode
    assert config["signup_enabled"] is signup
    assert ("create account" in config["login_methods"][0]["label"]) is signup
    retained = {**files, "config/auth.yaml": rendered["config/auth.yaml"]}
    delta = materialize_auth_scaffold(retained, auth_mode=None)
    assert "config/auth.yaml" not in delta
    assert retained["config/auth.yaml"] == rendered["config/auth.yaml"]


def test_plan_auth_mode_taxonomy_matches_runtime():
    from typing import get_args

    from mozaiksai.core.runtime.app.auth_contract import AuthMode
    path = FACTORY_APP.parent / "workflows/AppGenerator/structured_outputs.yaml"
    models = yaml.safe_load(path.read_text(encoding="utf-8"))["models"]
    assert set(models["AppAuthMode"]["values"]) == set(get_args(AuthMode))


@pytest.mark.parametrize(("strategy", "mode", "roles", "witness", "outcome"), [
    ("public", "private_workspace", [], "verified", "ready"),
    ("basic-login", "private_workspace", [], "verified", "ready"),
    ("third-party", "brokered_oidc", [], "verified", "needs_revision"),
    ("third-party", None, [], "verified", "ready"),
    ("third-party", None, ["owner"], "verified", "needs_revision"),
    ("third-party", "public_self_signup", [], "verified", "needs_revision"),
    ("basic-login", "public_self_signup", [], "verified", "needs_revision"),
    ("role-based", "private_workspace", ["owner"], "verified", "needs_revision"),
    ("public", "private_workspace", [], "wrong-record", "needs_revision"),
    ("public", "private_workspace", [], "absent", "needs_revision"),
    ("basic-login", "public_self_signup", [], "absent", "ready"),
])
def test_feature_plan_preserves_verified_login_and_auth_targeted_revisions(strategy, mode, roles, witness, outcome):
    from factory_app.workflows.AppGenerator.tools.app_plan_review import review_app_build_plan
    from tests.test_app_plan_review import _revision_with_form

    plan, context, _, _ = _revision_with_form("update_report")
    plan.update(auth_strategy=strategy, auth_mode=mode, roles=roles)
    if witness != "absent":
        context.set("retained_feature_login", {
            "source_artifact_version_id": "v4" if witness == "verified" else "other",
            "auth_strategy": "basic-login", "auth_mode": "brokered_oidc",
        })
    result = review_app_build_plan(AppBuildPlan=plan, context_variables=context)
    assert result["outcome"] == outcome, result
    if outcome == "ready":
        cached = context.get("app_build_plan")
        assert cached["auth_strategy"] == "basic-login" and not cached["roles"]
        assert cached["auth_mode"] == ("brokered_oidc" if witness == "verified" else mode)


@pytest.mark.parametrize(("cached_mode", "reject"), [("private_workspace", False), ("public_self_signup", True)])
async def test_resumed_feature_dispatch_keeps_verified_sign_in_policy(cached_mode, reject):
    from factory_app.workflows.AppGenerator.tools.app_plan_review import review_app_build_plan
    from factory_app.workflows.AppGenerator.tools.hydrate_app_build_plan_context import (
        hydrate_app_build_plan_context,
    )
    from mozaiksai.core.workflow.context.frozen import detach
    from tests.test_app_plan_review import _revision_with_form

    plan, context, _, _ = _revision_with_form("update_report")
    context.set("retained_feature_login", {
        "source_artifact_version_id": "v4", "auth_mode": "brokered_oidc", "auth_strategy": "basic-login",
    })
    plan.update(auth_strategy="basic-login", auth_mode=None, roles=[])
    assert review_app_build_plan(AppBuildPlan=plan, context_variables=context)["outcome"] == "ready"
    ready = detach(context.get("app_build_plan"))
    ready["auth_mode"] = cached_mode
    context.set("app_build_plan", ready)
    assert context.get("app_task_batch_items")
    if reject:
        with pytest.raises(ValueError, match="preserves the accepted sign-in strategy"):
            await hydrate_app_build_plan_context(context)
        assert context.get("app_build_plan") is None and not context.get("app_plan_ready")
        assert not context.get("app_task_batch_items")
    else:
        assert (await hydrate_app_build_plan_context(context))["reason"] == "task_batch_items_already_present"
        assert context.get("app_build_plan")["auth_mode"] == "brokered_oidc"


def test_approved_auth_mode_change_updates_existing_intent_without_replacing_provider_setup(auth_document):
    from factory_app.workflows.AppGenerator.tools.render_auth_scaffold import (
        materialize_auth_scaffold,
    )
    before = deepcopy(auth_document)
    files = {"app.json": json.dumps({"appName":"App","authRequired":True}), "config/auth.yaml":yaml.safe_dump(before)}
    changed = yaml.safe_load(materialize_auth_scaffold(files, auth_mode="public_self_signup")["config/auth.yaml"])
    assert changed["mode"] == "public_self_signup"
    assert changed["signup_enabled"] is True
    assert changed["login_methods"][0]["label"] == "Sign in or create account"
    for field in before.keys() - {"mode", "signup_enabled", "login_methods"}:
        assert changed[field] == before[field]
    files["config/auth.yaml"] = yaml.safe_dump(changed)
    private = yaml.safe_load(materialize_auth_scaffold(files, auth_mode="private_workspace")["config/auth.yaml"])
    assert private["mode"] == "private_workspace"
    assert private["signup_enabled"] is False
    assert private["login_methods"][0]["label"] == "Sign in"
