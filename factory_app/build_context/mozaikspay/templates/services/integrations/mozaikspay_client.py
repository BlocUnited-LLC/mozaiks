"""Thin MozaiksPay billing client for generated SaaS apps.

This file is copied to:
    services/integrations/mozaikspay_client.py

It is consumer-side adapter code. It must not import provider-owned modules,
call payment provider directly, store secrets, or create a token usage ledger.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from mozaiksai.core.runtime.composition.module_executor import ModuleDependencyUnavailableError

_DEFAULT_TIMEOUT = 20.0
_MAX_RETRIES = 2
_CONNECTOR_SERVICE = "mozaikspay"
_PROVIDER_API_PREFIX = "/api/mozaikspay/v1"
_CONTRACT_VERSION = "mozaiks.provider_api_contract.v1"


class MozaiksPayError(Exception):
    """Base exception for MozaiksPay client errors."""


class MozaiksPayConfigurationError(MozaiksPayError, ModuleDependencyUnavailableError):
    """Raised when MozaiksPay provider config is unavailable."""


class MozaiksPayHTTPError(MozaiksPayError):
    """Raised when the platform returns a non-2xx HTTP status."""

    def __init__(self, status_code: int, detail: str = "") -> None:
        self.status_code = status_code
        super().__init__(f"HTTP {status_code}: {detail}")


class MozaiksPayApplicationError(MozaiksPayError):
    """Raised when the platform returns success=false."""

    def __init__(self, error: str) -> None:
        self.error = error
        super().__init__(error)


@dataclass(frozen=True)
class MozaiksPayConnectorSettings:
    api_base: str | None = None
    api_key: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    runtime_base: str | None = None
    source: str = "unconfigured"

    @property
    def has_provider_credentials(self) -> bool:
        return bool(self.api_base and (self.api_key or (self.client_id and self.client_secret)))


ConnectorSettingsLoader = Callable[[str | None], Awaitable[MozaiksPayConnectorSettings | None]]


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _env_settings() -> MozaiksPayConnectorSettings:
    api_base = _clean(os.getenv("MOZAIKSPAY_API_BASE")) or None
    runtime_base = _clean(os.getenv("MOZAIKS_APP_URL")) or None
    return MozaiksPayConnectorSettings(
        api_base=api_base,
        api_key=_clean(os.getenv("MOZAIKSPAY_API_KEY")) or None,
        client_id=_clean(os.getenv("MOZAIKSPAY_CLIENT_ID")) or None,
        client_secret=_clean(os.getenv("MOZAIKSPAY_CLIENT_SECRET")) or None,
        runtime_base=runtime_base,
        source="env",
    )


async def _load_connector_settings(app_id: str | None) -> MozaiksPayConnectorSettings | None:
    """Load app-scoped MozaiksPay connector config when Studio stored it.

    The connector record stores only frontend-safe config. The client secret is
    fetched from the configured connector vault. Only an absent connector record
    permits environment configuration; unreadable or incomplete saved connectors
    fail closed.
    """

    if not app_id:
        return None
    try:
        from mozaiksai.core.data.persistence.connector_store import ConnectorStore
        from mozaiksai.core.secrets import get_connector_vault_backend

        record = await ConnectorStore().get(scope=ConnectorStore.SCOPE_APP, scope_id=str(app_id), service=_CONNECTOR_SERVICE)
        if record is None:
            return None
        if not isinstance(record, dict):
            raise MozaiksPayConfigurationError("The saved MozaiksPay connector is invalid. Reconnect it.")
        raw_public_config = record.get("public_config")
        public_config: dict[str, Any] = raw_public_config if isinstance(raw_public_config, dict) else {}
        secret_result = await get_connector_vault_backend().get_secret(
            scope=ConnectorStore.SCOPE_APP,
            scope_id=str(app_id),
            service=_CONNECTOR_SERVICE,
        )
        credential = _clean(secret_result.get("secret_value")) if isinstance(secret_result, dict) else ""
        api_base = _clean(public_config.get("api_base")) or _clean(public_config.get("base_url")) or None
        client_id = _clean(public_config.get("client_id")) or None
        runtime_base = _clean(public_config.get("runtime_base")) or _clean(os.getenv("MOZAIKS_APP_URL")) or None
        api_key = credential if not client_id else ""
        client_secret = credential if client_id else ""
        if not api_base or not credential or secret_result.get("success") is not True or secret_result.get("status") != "found":
            raise MozaiksPayConfigurationError(
                "The saved MozaiksPay connector is incomplete or its scoped secret is unavailable. Reconnect it."
            )
        return MozaiksPayConnectorSettings(
            api_base=api_base,
            api_key=api_key or None,
            client_id=client_id,
            client_secret=client_secret or None,
            runtime_base=runtime_base,
            source="connector",
        )
    except MozaiksPayConfigurationError:
        raise
    except Exception:
        raise MozaiksPayConfigurationError(
            "The app-scoped MozaiksPay connector could not be loaded. Check its configuration and secret backend."
        ) from None


def _authorization_header(value: str) -> str:
    return value if value.lower().startswith(("bearer ", "basic ")) else f"Bearer {value}"


class MozaiksPayClient:
    """App-side client for MozaiksPay SaaS billing surfaces."""

    def __init__(
        self,
        api_base: str | None = None,
        runtime_base: str | None = None,
        api_key: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        auth_token: str | None = None,
        app_id: str | None = None,
        timeout_seconds: float = _DEFAULT_TIMEOUT,
        connector_settings_loader: ConnectorSettingsLoader | None = None,
    ) -> None:
        self._api_base = _clean(api_base) or None
        self._runtime_base = _clean(runtime_base) or None
        self._api_key = _clean(api_key) or None
        self._client_id = _clean(client_id) or None
        self._client_secret = _clean(client_secret) or None
        self._auth_token = _clean(auth_token) or None
        self._app_id = _clean(app_id) or None
        self._timeout = timeout_seconds
        self._connector_settings_loader = connector_settings_loader or _load_connector_settings
        self._settings_cache: MozaiksPayConnectorSettings | None = None

    async def get_subscription_status(self) -> dict[str, Any]:
        """Return safe plan display fields from MozaiksPay."""
        return await self.get_subscription_status_for_scope()

    async def readiness(self) -> dict[str, Any]:
        """Return provider readiness without activating billing or mutating state."""
        settings = await self._settings()
        self._require_provider_credentials(settings)
        api_base = settings.api_base
        if not api_base:
            raise MozaiksPayConfigurationError("MozaiksPay provider API base is required.")
        return await self._request(
            "GET",
            f"{api_base.rstrip('/')}{_PROVIDER_API_PREFIX}/health",
            settings=settings,
            provider_auth=True,
        )

    async def get_subscription_status_for_scope(
        self,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Return safe plan display fields for an app-owned billing scope."""
        settings = await self._settings()
        self._require_provider_credentials(settings)
        api_base = settings.api_base
        if not api_base:
            raise MozaiksPayConfigurationError("MozaiksPay provider API base is required.")
        return await self._request(
            "GET",
            f"{api_base.rstrip('/')}{_PROVIDER_API_PREFIX}/subscription/status",
            params=_scope_params(user_id=user_id, tenant_id=tenant_id, workspace_id=workspace_id),
            settings=settings,
            provider_auth=True,
        )

    async def get_usage_status(self, *, limit: int = 500) -> dict[str, Any]:
        """Return runtime AI token usage for the current app user."""
        return await self.get_runtime_ai_usage(limit=limit)

    async def get_runtime_ai_usage(self, *, limit: int = 500) -> dict[str, Any]:
        """Return OSS runtime AI usage from this generated app's /api/me/usage."""
        settings = await self._settings()
        runtime_base = (settings.runtime_base or "").rstrip("/")
        if not runtime_base:
            raise MozaiksPayConfigurationError(
                "MOZAIKS_APP_URL is not set. Configure the generated app runtime URL for usage display; "
                "MOZAIKSPAY_API_BASE is only the MozaiksPay provider host."
            )
        bounded_limit = max(1, min(int(limit or 1), 1000))
        return await self._request(
            "GET",
            f"{runtime_base}/api/me/usage?limit={bounded_limit}",
            settings=settings,
            provider_auth=False,
        )

    async def create_billing_portal_session(
        self,
        *,
        return_url: str,
        user_id: str | None = None,
        tenant_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a hosted billing portal redirect session."""
        settings = await self._settings()
        self._require_provider_credentials(settings)
        api_base = settings.api_base
        if not api_base:
            raise MozaiksPayConfigurationError("MozaiksPay provider API base is required.")
        payload = {
            "return_url": return_url,
            **_scope_params(user_id=user_id, tenant_id=tenant_id, workspace_id=workspace_id),
        }
        return await self._request(
            "POST",
            f"{api_base.rstrip('/')}{_PROVIDER_API_PREFIX}/billing-portal/session",
            json=payload,
            settings=settings,
            provider_auth=True,
        )

    async def create_subscription_checkout_session(
        self,
        *,
        plan_id: str,
        revision: int | None = None,
        success_url: str,
        cancel_url: str,
        customer_email: str | None = None,
        user_id: str | None = None,
        tenant_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a hosted subscription checkout redirect session."""
        settings = await self._settings()
        self._require_provider_credentials(settings)
        api_base = settings.api_base
        if not api_base:
            raise MozaiksPayConfigurationError("MozaiksPay provider API base is required.")
        payload = {
            "plan_id": plan_id,
            **({"revision": revision} if revision is not None else {}),
            "success_url": success_url,
            "cancel_url": cancel_url,
            "customer_email": _clean(customer_email),
            **_scope_params(user_id=user_id, tenant_id=tenant_id, workspace_id=workspace_id),
        }
        return await self._request(
            "POST",
            f"{api_base.rstrip('/')}{_PROVIDER_API_PREFIX}/subscription/checkout-session",
            json=payload,
            settings=settings,
            provider_auth=True,
            retries=0,
        )

    async def create_token_top_up_session(
        self,
        *,
        product_id: str,
        success_url: str,
        cancel_url: str,
        wallet_id: str,
        token_amount: int,
        amount_cents: int,
        currency: str = "usd",
        user_id: str | None = None,
        tenant_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a hosted token top-up checkout session when the provider supports it."""
        settings = await self._settings()
        self._require_provider_credentials(settings)
        api_base = settings.api_base
        if not api_base:
            raise MozaiksPayConfigurationError("MozaiksPay provider API base is required.")
        payload: dict[str, Any] = {
            "product_id": product_id,
            "wallet_id": wallet_id,
            "token_amount": int(token_amount),
            "amount_cents": int(amount_cents),
            "currency": currency,
            "success_url": success_url,
            "cancel_url": cancel_url,
            **_scope_params(user_id=user_id, tenant_id=tenant_id, workspace_id=workspace_id),
        }
        return await self._request(
            "POST",
            f"{api_base.rstrip('/')}{_PROVIDER_API_PREFIX}/tokens/top-up-session",
            json=payload,
            settings=settings,
            provider_auth=True,
        )

    async def subscription_review(
        self, *, user_id: str, tenant_id: str | None, workspace_id: str | None,
        review_id: str | None, decision: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        settings = await self._settings()
        self._require_provider_credentials(settings)
        if not settings.api_base or not settings.api_base.startswith("https://"):
            raise MozaiksPayConfigurationError("Subscription review requires an HTTPS provider.")
        payload: dict[str, Any] = _scope_params(user_id=user_id, tenant_id=tenant_id, workspace_id=workspace_id)
        endpoint = "review"
        if review_id:
            payload["review_id"] = review_id
        if decision is not None:
            endpoint = "decision"
            payload.update(action=decision["action"], version=decision["version"])
            if decision["action"] == "switch":
                payload["plan_id"] = decision["plan_id"]
        from mozaiksai.core.billing.subscriber_authority import deployment_subscriber_proof

        try:
            proof = deployment_subscriber_proof(app_id=self._app_id or "", operation=endpoint, payload=payload)
        except ValueError:
            raise MozaiksPayConfigurationError("Subscription review requires a managed deployment.") from None
        return await self._request(
            "POST", f"{settings.api_base.rstrip('/')}{_PROVIDER_API_PREFIX}/subscription/{endpoint}",
            json=payload, settings=settings, provider_auth=True, retries=0 if decision else _MAX_RETRIES,
            subscriber_proof=proof,
        )

    async def subscription_catalog(self) -> dict[str, Any] | None:
        """An absent connector uses local terms. Never downgrade on an error."""
        settings = await self._resolve_settings()
        if not any((settings.api_base, settings.api_key, settings.client_id, settings.client_secret)):
            return None
        self._require_provider_credentials(settings)
        if not settings.api_base or not settings.api_base.startswith("https://"):
            raise MozaiksPayConfigurationError("The managed catalog requires an HTTPS provider.")
        return await self._request(
            "POST", f"{settings.api_base.rstrip('/')}{_PROVIDER_API_PREFIX}/subscription/catalog",
            json={}, settings=settings, provider_auth=True,
        )

    async def _settings(self) -> MozaiksPayConnectorSettings:
        settings = await self._resolve_settings()
        if not settings.api_base:
            raise MozaiksPayConfigurationError(
                "MozaiksPay is not configured. Add the mozaikspay connector or set MOZAIKSPAY_API_BASE."
            )
        return settings

    async def _resolve_settings(self) -> MozaiksPayConnectorSettings:
        if self._settings_cache is not None:
            return self._settings_cache

        connector = await self._connector_settings_loader(self._app_id)
        if connector is not None and not connector.has_provider_credentials:
            raise MozaiksPayConfigurationError("The saved MozaiksPay connector is incomplete. Reconnect it.")
        selected = connector if connector is not None else _env_settings()
        settings = MozaiksPayConnectorSettings(
            api_base=self._api_base or selected.api_base,
            api_key=self._api_key or selected.api_key,
            client_id=self._client_id or selected.client_id,
            client_secret=self._client_secret or selected.client_secret,
            runtime_base=self._runtime_base or selected.runtime_base,
            source="explicit" if self._api_base or self._api_key or self._client_id or self._client_secret else selected.source,
        )
        self._settings_cache = settings
        return settings

    @staticmethod
    def _require_provider_credentials(settings: MozaiksPayConnectorSettings) -> None:
        if not settings.has_provider_credentials:
            raise MozaiksPayConfigurationError(
                "MozaiksPay provider credentials are required. Configure the mozaikspay "
                "connector with api_base and api_key, or set MOZAIKSPAY_API_KEY. "
                "Client ID and client secret credentials are also accepted when issued "
                "by the hosted MozaiksPay service."
            )

    async def _request(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        settings: MozaiksPayConnectorSettings,
        provider_auth: bool,
        retries: int = _MAX_RETRIES,
        subscriber_proof: str | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-MozaiksPay-Contract-Version": _CONTRACT_VERSION,
        }
        provider_credential = settings.api_key or settings.client_secret
        if subscriber_proof:
            headers["X-Mozaiks-Subscriber-Proof"] = subscriber_proof
        if provider_auth and provider_credential:
            if not settings.api_key and settings.client_id:
                headers["X-MozaiksPay-Client-Id"] = settings.client_id
            headers["Authorization"] = _authorization_header(provider_credential)
        elif self._auth_token:
            headers["Authorization"] = _authorization_header(self._auth_token)

        response: httpx.Response | None = None
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.request(method, url, json=json, params=params, headers=headers)
                if response.status_code not in {408, 429, 500, 502, 503, 504}:
                    break
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                last_error = exc
                if attempt >= retries:
                    detail = "Request timed out" if isinstance(exc, httpx.TimeoutException) else "Network error"
                    raise MozaiksPayHTTPError(0, f"{detail}: {exc}") from exc
                continue

        if response is None:
            raise MozaiksPayHTTPError(0, f"Network error: {last_error}")

        if not response.is_success:
            detail = ""
            try:
                detail = response.json().get("detail") or response.text[:200]
            except Exception:
                detail = response.text[:200]
            raise MozaiksPayHTTPError(response.status_code, detail)

        try:
            data: dict[str, Any] = response.json()
        except Exception as exc:
            raise MozaiksPayHTTPError(response.status_code, "Non-JSON response body") from exc

        if data.get("success") is False and "error" in data:
            raise MozaiksPayApplicationError(str(data["error"]))

        return data


def _scope_params(
    *,
    user_id: str | None = None,
    tenant_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, str]:
    return {
        key: value
        for key, value in {
            "user_id": _clean(user_id),
            "tenant_id": _clean(tenant_id),
            "workspace_id": _clean(workspace_id),
        }.items()
        if value
    }
