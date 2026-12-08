"""
Keycloak auth adapter.

Validates Keycloak JWT tokens with Keycloak-specific claim mappings.

Keycloak JWTs have the following structure:
- sub: User UUID
- email: User email
- email_verified: Whether the realm verified that email (the "email" client scope)
- preferred_username: Username
- realm_access.roles: Realm-level roles
- resource_access.{client}.roles: Client-level roles
- azp: Authorized party (the OAuth client that requested the token)

App and tenant identity come from explicit claims (``app_id`` and
``tenant_id`` by default), which a realm adds with a hardcoded-claim mapper on
the app's client, as Studio's preview registrar does. ``azp`` names the browser
client, not the app: Studio's own client is ``mozaiks-studio`` while it serves
app ``mozaiks-factory``, so binding tokens to ``azp`` refused Studio's operator.
"""

from collections.abc import Mapping
from typing import Any

import jwt
from jwt import PyJWKClient

from logs.logging_config import get_core_logger
from mozaiksai.core.auth.adapters.base import (
    AuthError,
    BaseAuthAdapter,
    UserClaims,
    claim_is_true,
)

logger = get_core_logger("auth.keycloak")
ACCESS_TOKEN_TYPE_CLAIM = "typ"
ACCESS_TOKEN_TYPE_VALUE = "Bearer"


def keycloak_issuer(server_url: str, realm: str) -> str:
    """Return the issuer URL Keycloak uses for a realm."""
    return f"{server_url.rstrip('/')}/realms/{realm}"


def _claim_value(raw_claims: dict[str, Any], claim_name: str) -> str | None:
    if not claim_name:
        return None
    value = raw_claims.get(claim_name)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


class KeycloakAuthAdapter(BaseAuthAdapter):
    """
    Auth adapter for Keycloak authentication.

    Handles Keycloak-specific JWT structure and role extraction from
    realm_access and resource_access claims.

    Configuration via environment variables:
        KEYCLOAK_URL: Keycloak server URL (e.g., https://keycloak.example.com)
        KEYCLOAK_REALM: Realm name
        KEYCLOAK_CLIENT_ID: Required. Client ID every token's ``aud`` claim is
            verified against. Keycloak adds it to access tokens through an
            Audience mapper on that client.

    The adapter automatically constructs:
        - JWKS URL: {KEYCLOAK_URL}/realms/{KEYCLOAK_REALM}/protocol/openid-connect/certs
        - Issuer: {KEYCLOAK_URL}/realms/{KEYCLOAK_REALM}

    Example:
        KEYCLOAK_URL=https://keycloak.example.com
        KEYCLOAK_REALM=myrealm
        KEYCLOAK_CLIENT_ID=my-app
    """

    name = "keycloak"

    def __init__(
        self,
        keycloak_url: str | None = None,
        realm: str | None = None,
        client_id: str | None = None,
        settings: Mapping[str, str] | None = None,
    ):
        super().__init__(settings)
        self._keycloak_url = (keycloak_url or self._setting("KEYCLOAK_URL")).rstrip("/")
        self._realm = realm or self._setting("KEYCLOAK_REALM")
        self._client_id = client_id or self._setting("KEYCLOAK_CLIENT_ID")
        self._app_id_claim = self._setting("KEYCLOAK_APP_ID_CLAIM", "app_id")
        self._tenant_id_claim = self._setting("KEYCLOAK_TENANT_ID_CLAIM", "tenant_id")
        self._workspace_id_claim = self._setting("KEYCLOAK_WORKSPACE_ID_CLAIM", "workspace_id")
        self._jwks_client: PyJWKClient | None = None

    @property
    def _jwks_url(self) -> str:
        """Construct JWKS URL from Keycloak config."""
        return f"{self._issuer}/protocol/openid-connect/certs"

    @property
    def _issuer(self) -> str:
        """Expected issuer claim."""
        return keycloak_issuer(self._keycloak_url, self._realm)

    def _get_jwks_client(self) -> PyJWKClient:
        """Get or create JWKS client."""
        if self._jwks_client is None:
            if not self._keycloak_url or not self._realm:
                raise AuthError(
                    "KEYCLOAK_URL and KEYCLOAK_REALM must be configured",
                    500,
                    self.name,
                )
            self._jwks_client = PyJWKClient(self._jwks_url)
        return self._jwks_client

    async def validate_token(self, token: str) -> UserClaims:
        """
        Validate a Keycloak JWT token.

        Args:
            token: The raw JWT string (without "Bearer " prefix)

        Returns:
            UserClaims with Keycloak user information

        Raises:
            AuthError on validation failure
        """
        if not token or not token.strip():
            raise AuthError("Missing access token", 401, self.name)

        token = token.strip()

        audience = (self._client_id or "").strip()
        if not audience:
            # Fail closed: never validate a token without binding it to this
            # client's audience. Registry resolution refuses this
            # configuration at startup; this guards adapters constructed
            # directly.
            raise AuthError(
                "KEYCLOAK_CLIENT_ID is not configured; refusing to validate "
                "tokens without audience verification.",
                500,
                self.name,
            )

        try:
            jwks_client = self._get_jwks_client()
            signing_key = jwks_client.get_signing_key_from_jwt(token)

            decode_options = {
                "verify_signature": True,
                "verify_exp": True,
                "verify_iat": True,
                "verify_iss": True,
                "verify_aud": True,
                "require": ["exp", "iss", "sub", "aud"],
            }

            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=audience,
                issuer=self._issuer,
                options=decode_options,  # type: ignore[arg-type]
            )
            if claims.get(ACCESS_TOKEN_TYPE_CLAIM) != ACCESS_TOKEN_TYPE_VALUE:
                raise AuthError("Token is not a Keycloak access token", 401, self.name)
        except jwt.PyJWKClientError as e:
            logger.warning("JWKS error: %s", e)
            raise AuthError("Failed to verify token signature", 401, self.name) from e
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("Token has expired", 401, self.name) from exc
        except jwt.InvalidAudienceError as exc:
            raise AuthError("Invalid token audience", 401, self.name) from exc
        except jwt.MissingRequiredClaimError as exc:
            raise AuthError(f"Token missing required claim: {exc.claim}", 401, self.name) from exc
        except jwt.InvalidIssuerError as exc:
            raise AuthError("Invalid token issuer", 401, self.name) from exc
        except jwt.InvalidSignatureError as exc:
            raise AuthError("Invalid token signature", 401, self.name) from exc
        except jwt.DecodeError as e:
            logger.warning("Token decode error: %s", e)
            raise AuthError("Invalid token format", 401, self.name) from e
        except AuthError:
            raise
        except Exception as e:
            logger.error("Token validation error: %s", e, exc_info=True)
            raise AuthError("Token validation failed", 401, self.name) from e

        return self._extract_claims(claims)

    def _extract_claims(self, raw_claims: dict[str, Any]) -> UserClaims:
        """Extract standardized claims from Keycloak JWT."""
        # User ID from sub claim
        user_id = raw_claims.get("sub")
        if not user_id:
            raise AuthError("Token missing user ID (sub)", 401, self.name)

        # Email from email claim
        email = raw_claims.get("email")

        # Name from name or preferred_username
        name = raw_claims.get("name") or raw_claims.get("preferred_username")

        # Extract roles from realm_access and resource_access
        roles = self._extract_roles(raw_claims)

        # Keycloak uses scope claim (space-separated)
        scope_str = raw_claims.get("scope", "")
        scopes = [s.strip() for s in scope_str.split() if s.strip()]

        return UserClaims(
            user_id=str(user_id),
            email=str(email) if email else None,
            email_verified=bool(email) and claim_is_true(raw_claims, "email_verified"),
            name=str(name) if name else None,
            roles=roles,
            scopes=scopes,
            raw_claims=raw_claims,
            provider=self.name,
            app_id=_claim_value(raw_claims, self._app_id_claim),
            tenant_id=_claim_value(raw_claims, self._tenant_id_claim),
            workspace_id=_claim_value(raw_claims, self._workspace_id_claim),
        )

    def _extract_roles(self, claims: dict[str, Any]) -> list[str]:
        """
        Extract roles from Keycloak's nested structure.

        Keycloak stores roles in:
        - realm_access.roles: Realm-level roles
        - resource_access.{client_id}.roles: Client-level roles
        """
        roles = []

        # Realm-level roles
        realm_access = claims.get("realm_access", {})
        realm_roles = realm_access.get("roles", [])
        if isinstance(realm_roles, list):
            roles.extend(realm_roles)

        # Client-level roles (if client_id is configured)
        if self._client_id:
            resource_access = claims.get("resource_access", {})
            client_access = resource_access.get(self._client_id, {})
            client_roles = client_access.get("roles", [])
            if isinstance(client_roles, list):
                roles.extend(client_roles)

        return roles

    def is_enabled(self) -> bool:
        """Check if Keycloak is configured, including the audience client ID."""
        return bool(self._keycloak_url and self._realm and (self._client_id or "").strip())
