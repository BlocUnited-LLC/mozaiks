"""
Tests for OSS auth OIDC discovery — provider-neutrality and configuration hygiene.

Covers:
  1. No proprietary CIAM URL/tenant ID in OSS defaults.
  2. A missing discovery URL produces a clear RuntimeError, not silent CIAM fallback.
  3. The error names the configuration variables to set.
  4. The discovery client is bound to its constructor input and never reads the
     environment.
  5. The JWT adapter composes its discovery URL from explicit
     MOZAIKS_OIDC_DISCOVERY_URL, or MOZAIKS_OIDC_AUTHORITY (+ TENANT_ID).
  6. JWT adapter defaults carry no proprietary authority or scope.
  7. Explicit AUTH_REQUIRED_SCOPE and OIDC authority still load.
  8. Auth adapter registry auto-detection behavior is unchanged.
  9. Hygiene scan: no proprietary strings appear in auth source files.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_AUTH_ROOT = Path(__file__).resolve().parents[1] / "mozaiksai" / "core" / "auth"

_PROPRIETARY_STRINGS = [
    "mozaiks.ciamlogin.com",
    "9d0073d5-42e8-46f0-a325-5b4be7b1a38d",
    "api://mozaiks-auth",
]


def _read_auth_sources() -> str:
    """Concatenate all .py source files under mozaiksai/core/auth/ for scanning."""
    parts: list[str] = []
    for path in sorted(_AUTH_ROOT.rglob("*.py")):
        try:
            parts.append(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 1. Hygiene: no proprietary strings in OSS auth sources
# ---------------------------------------------------------------------------

class TestNoProprietaryStringsInOssAuthSources:
    def test_ciam_authority_not_in_source(self) -> None:
        source = _read_auth_sources()
        assert "mozaiks.ciamlogin.com" not in source, (
            "Proprietary CIAM authority URL found in OSS auth sources"
        )

    def test_ciam_tenant_id_not_in_source(self) -> None:
        source = _read_auth_sources()
        assert "9d0073d5-42e8-46f0-a325-5b4be7b1a38d" not in source, (
            "Proprietary CIAM tenant ID found in OSS auth sources"
        )

    def test_ciam_audience_not_in_source(self) -> None:
        source = _read_auth_sources()
        assert "api://mozaiks-auth" not in source, (
            "Proprietary audience string 'api://mozaiks-auth' found in OSS auth sources"
        )


# ---------------------------------------------------------------------------
# 2 & 3. OIDCDiscoveryClient — missing URL raises, does not fall back
# ---------------------------------------------------------------------------

class TestDiscoveryClientWithNoUrl:
    def test_no_url_sets_discovery_url_to_none(self) -> None:
        from mozaiksai.core.auth.discovery import OIDCDiscoveryClient

        assert OIDCDiscoveryClient().discovery_url is None

    @pytest.mark.asyncio
    async def test_no_url_get_discovery_raises_runtime_error(self) -> None:
        from mozaiksai.core.auth.discovery import OIDCDiscoveryClient

        with pytest.raises(RuntimeError, match="OIDC discovery is not configured"):
            await OIDCDiscoveryClient().get_discovery()

    @pytest.mark.asyncio
    async def test_error_message_names_env_vars(self) -> None:
        from mozaiksai.core.auth.discovery import OIDCDiscoveryClient

        with pytest.raises(RuntimeError) as exc_info:
            await OIDCDiscoveryClient().get_discovery()

        msg = str(exc_info.value)
        assert "MOZAIKS_OIDC_AUTHORITY" in msg or "MOZAIKS_OIDC_DISCOVERY_URL" in msg


# ---------------------------------------------------------------------------
# 4. The client is bound to its constructor input and never reads the env
# ---------------------------------------------------------------------------

class TestDiscoveryClientBinding:
    def test_constructor_url_is_used(self) -> None:
        from mozaiksai.core.auth.discovery import OIDCDiscoveryClient

        client = OIDCDiscoveryClient(discovery_url="https://auth.example.org/openid-configuration")
        assert client.discovery_url == "https://auth.example.org/openid-configuration"

    def test_client_never_reads_environment(self) -> None:
        env = {
            "MOZAIKS_OIDC_DISCOVERY_URL": "https://env.example.com/.well-known",
            "MOZAIKS_OIDC_AUTHORITY": "https://env-authority.example.com",
            "AUTH_DISCOVERY_CACHE_TTL": "99",
        }
        with patch.dict(os.environ, env):
            from mozaiksai.core.auth.cache_ttl import DEFAULT_DISCOVERY_CACHE_TTL_SECONDS
            from mozaiksai.core.auth.discovery import OIDCDiscoveryClient

            bound = OIDCDiscoveryClient(
                discovery_url="https://snapshot.example.com/.well-known",
                cache_ttl=31,
            )
            empty = OIDCDiscoveryClient()

        assert bound.discovery_url == "https://snapshot.example.com/.well-known"
        assert bound.cache_ttl_seconds == 31
        # Nothing supplied: discovery is unavailable, whatever the environment says.
        assert empty.discovery_url is None
        assert empty.cache_ttl_seconds == DEFAULT_DISCOVERY_CACHE_TTL_SECONDS


# ---------------------------------------------------------------------------
# 5. The JWT adapter composes its discovery URL from its configuration
# ---------------------------------------------------------------------------

def _adapter_discovery_url(settings: dict[str, str]) -> str | None:
    from mozaiksai.core.auth.adapters.jwt_adapter import GenericJWTAdapter, JWTAdapterConfig

    adapter = GenericJWTAdapter(config=JWTAdapterConfig.from_env({"AUTH_AUDIENCE": "api", **settings}))
    return adapter._get_discovery_client().discovery_url


class TestAdapterDiscoveryUrl:
    def test_explicit_discovery_url_is_used(self) -> None:
        assert _adapter_discovery_url({
            "MOZAIKS_OIDC_DISCOVERY_URL": "https://idp.example.com/.well-known/openid-configuration",
            "MOZAIKS_OIDC_AUTHORITY": "https://ignored.example.com",
        }) == "https://idp.example.com/.well-known/openid-configuration"

    def test_authority_and_tenant_compose_discovery_url(self) -> None:
        assert _adapter_discovery_url({
            "MOZAIKS_OIDC_AUTHORITY": "https://login.example.com",
            "MOZAIKS_OIDC_TENANT_ID": "tenant-abc-123",
        }) == "https://login.example.com/tenant-abc-123/v2.0/.well-known/openid-configuration"

    def test_authority_without_tenant_uses_bare_well_known(self) -> None:
        assert _adapter_discovery_url({
            "MOZAIKS_OIDC_AUTHORITY": "https://auth.example.org",
        }) == "https://auth.example.org/.well-known/openid-configuration"

    def test_trailing_slash_on_authority_is_stripped(self) -> None:
        url = _adapter_discovery_url({
            "MOZAIKS_OIDC_AUTHORITY": "https://login.example.com/",
            "MOZAIKS_OIDC_TENANT_ID": "t1",
        })
        assert url is not None
        assert "//" not in url.replace("https://", ""), (
            "Double-slash in discovery URL from trailing slash on authority"
        )

    def test_no_authority_leaves_discovery_unconfigured(self) -> None:
        assert _adapter_discovery_url({}) is None


# ---------------------------------------------------------------------------
# 6. JWT adapter defaults carry no proprietary authority or scope
# ---------------------------------------------------------------------------

class TestJwtAdapterConfigProviderNeutralDefaults:
    def _load_config(self) -> Any:
        from mozaiksai.core.auth.adapters.jwt_adapter import JWTAdapterConfig

        return JWTAdapterConfig.from_env({})

    def test_default_oidc_authority_is_empty(self) -> None:
        config = self._load_config()
        assert config.oidc_authority == "", (
            f"Default oidc_authority must be empty, got: {config.oidc_authority!r}"
        )

    def test_default_oidc_tenant_id_is_empty(self) -> None:
        config = self._load_config()
        assert config.oidc_tenant_id == ""

    def test_default_required_scope_is_empty(self) -> None:
        config = self._load_config()
        assert config.required_scope == "", (
            f"Default required_scope must be empty, got: {config.required_scope!r}"
        )

    def test_no_proprietary_string_in_defaults(self) -> None:
        config = self._load_config()
        all_values = (
            config.oidc_authority
            + config.oidc_tenant_id
            + config.oidc_discovery_url
            + config.required_scope
            + config.audience
        )
        for s in _PROPRIETARY_STRINGS:
            assert s not in all_values, (
                f"Proprietary string {s!r} found in JWT adapter defaults"
            )


# ---------------------------------------------------------------------------
# 7. Explicit AUTH_REQUIRED_SCOPE and OIDC authority still load
# ---------------------------------------------------------------------------

class TestJwtAdapterConfigExplicitValues:
    def test_explicit_required_scope_is_loaded(self) -> None:
        from mozaiksai.core.auth.adapters.jwt_adapter import JWTAdapterConfig

        config = JWTAdapterConfig.from_env({"AUTH_REQUIRED_SCOPE": "read:data"})
        assert config.required_scope == "read:data"

    def test_explicit_oidc_authority_is_loaded(self) -> None:
        from mozaiksai.core.auth.adapters.jwt_adapter import JWTAdapterConfig

        config = JWTAdapterConfig.from_env({"MOZAIKS_OIDC_AUTHORITY": "https://idp.myorg.com"})
        assert config.oidc_authority == "https://idp.myorg.com"


# ---------------------------------------------------------------------------
# 8. Auth adapter registry auto-detection behavior is unchanged
# ---------------------------------------------------------------------------

class TestAdapterRegistryAutoDetection:
    def _detect(self, env_overrides: dict[str, str]) -> str:
        """Run auto-detection with specific env overrides, return provider name."""
        clean = {
            k: v for k, v in os.environ.items()
            if k not in {
                "AUTH_PROVIDER", "AUTH_ENABLED",
                "SUPABASE_URL", "KEYCLOAK_URL", "KEYCLOAK_REALM", "KEYCLOAK_CLIENT_ID",
                "AUTH_JWKS_URL", "AUTH_ISSUER", "AUTH_AUDIENCE",
                "MOZAIKS_OIDC_AUTHORITY", "MOZAIKS_OIDC_DISCOVERY_URL",
            }
        }
        # Audience bindings are required configuration for the jwt and
        # keycloak providers but never a detection signal, so supplying them
        # here leaves provider selection unchanged.
        clean.update({"AUTH_AUDIENCE": "detect-api", "KEYCLOAK_CLIENT_ID": "detect-client"})
        clean.update(env_overrides)
        import mozaiksai.core.auth.adapters.registry as reg
        with patch.dict(os.environ, clean, clear=True):
            return reg.resolve_auth_config().provider

    def test_explicit_auth_provider_wins(self) -> None:
        assert self._detect({"AUTH_PROVIDER": "keycloak"}) == "keycloak"

    def test_auth_enabled_false_returns_none(self) -> None:
        assert self._detect({"AUTH_ENABLED": "false"}) == "none"

    def test_supabase_url_selects_supabase(self) -> None:
        assert self._detect({"SUPABASE_URL": "https://xyz.supabase.co"}) == "supabase"

    def test_keycloak_url_and_realm_select_keycloak(self) -> None:
        assert self._detect({
            "KEYCLOAK_URL": "https://kc.example.com",
            "KEYCLOAK_REALM": "myrealm",
        }) == "keycloak"

    def test_jwks_url_and_issuer_select_jwt(self) -> None:
        assert self._detect({
            "AUTH_JWKS_URL": "https://idp.example.com/.well-known/jwks.json",
            "AUTH_ISSUER": "https://idp.example.com",
        }) == "jwt"

    def test_oidc_authority_selects_jwt(self) -> None:
        assert self._detect({
            "MOZAIKS_OIDC_AUTHORITY": "https://idp.example.com",
        }) == "jwt"

    def test_oidc_discovery_url_selects_jwt(self) -> None:
        assert self._detect({
            "MOZAIKS_OIDC_DISCOVERY_URL": "https://idp.example.com/.well-known/openid-configuration",
        }) == "jwt"

    def test_no_config_defaults_to_none(self) -> None:
        assert self._detect({}) == "none"

