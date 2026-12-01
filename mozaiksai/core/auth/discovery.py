"""
OIDC Discovery document fetching and caching.

Fetches the OpenID Connect discovery document to obtain:
- jwks_uri: URL for JSON Web Key Set
- issuer: Expected token issuer

This makes JWT validation provider-agnostic by dynamically discovering endpoints.

OIDC discovery requires explicit configuration. The OSS runtime does not provide
a default identity provider. The JWT adapter resolves the discovery URL from its
own immutable configuration snapshot, set through one of:
  - MOZAIKS_OIDC_DISCOVERY_URL  — direct URL to the .well-known document
  - MOZAIKS_OIDC_AUTHORITY + MOZAIKS_OIDC_TENANT_ID  — computed discovery URL
  - AUTH_JWKS_URL + AUTH_ISSUER  — skip discovery entirely

This client never reads the environment itself.

Hosted deployments may set MOZAIKS_OIDC_AUTHORITY to their own identity provider.
"""

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

from logs.logging_config import get_core_logger
from mozaiksai.core.auth.cache_ttl import (
    DEFAULT_DISCOVERY_CACHE_TTL_SECONDS,
    cache_entry_is_expired,
)

logger = get_core_logger("auth.discovery")


# Canonical default lives in cache_ttl.py; aliased for local readability.
_DEFAULT_DISCOVERY_CACHE_TTL = DEFAULT_DISCOVERY_CACHE_TTL_SECONDS


@dataclass
class CachedDiscovery:
    """Cached OIDC discovery document with expiry."""

    document: dict[str, Any]
    fetched_at: float
    ttl_seconds: int

    def is_expired(self) -> bool:
        return cache_entry_is_expired(self.fetched_at, self.ttl_seconds, now=time.time())

    @property
    def jwks_uri(self) -> str | None:
        return self.document.get("jwks_uri")

    @property
    def issuer(self) -> str | None:
        return self.document.get("issuer")


class OIDCDiscoveryClient:
    """
    Async OIDC discovery client with in-memory caching.

    Fetches the .well-known/openid-configuration document and caches it.
    Thread-safe via asyncio.Lock.
    """

    def __init__(
        self,
        discovery_url: str | None = None,
        cache_ttl: int = _DEFAULT_DISCOVERY_CACHE_TTL,
    ):
        """
        Initialize OIDC discovery client.

        The client is bound to the discovery URL and TTL it is constructed with
        for its whole lifetime and never reads the environment, so an auth
        adapter's lazily created client always matches the immutable
        configuration snapshot that identifies the adapter.

        Args:
            discovery_url: Direct URL to the discovery document. When absent,
                           discovery is unavailable and get_discovery() raises
                           on first use.
            cache_ttl: Cache TTL in seconds.
        """
        self._discovery_url = discovery_url or None
        self._cache_ttl = cache_ttl
        self._cache: CachedDiscovery | None = None
        self._lock = asyncio.Lock()

    @property
    def cache_ttl_seconds(self) -> int:
        """The TTL this client was bound to at construction."""
        return self._cache_ttl

    @property
    def discovery_url(self) -> str | None:
        """Return the configured discovery URL, or None if not configured."""
        return self._discovery_url

    async def get_discovery(self) -> CachedDiscovery:
        """
        Get the OIDC discovery document (cached).

        Returns:
            CachedDiscovery with the document and metadata

        Raises:
            RuntimeError if OIDC authority is not configured or fetch fails (fail-closed)
        """
        if self._discovery_url is None:
            raise RuntimeError(
                "OIDC discovery is not configured. "
                "Set MOZAIKS_OIDC_DISCOVERY_URL, or set MOZAIKS_OIDC_AUTHORITY "
                "(and optionally MOZAIKS_OIDC_TENANT_ID) to enable discovery-based auth."
            )
        if self._cache is not None and not self._cache.is_expired():
            return self._cache

        return await self._fetch_discovery()

    async def get_jwks_uri(self) -> str:
        """
        Get the JWKS URI from the discovery document.

        Returns:
            The jwks_uri string

        Raises:
            RuntimeError if discovery fails or jwks_uri missing
        """
        discovery = await self.get_discovery()
        jwks_uri = discovery.jwks_uri
        if not jwks_uri:
            raise RuntimeError("Discovery document missing jwks_uri")
        return jwks_uri

    async def get_issuer(self) -> str:
        """
        Get the issuer from the discovery document.

        Returns:
            The issuer string

        Raises:
            RuntimeError if discovery fails or issuer missing
        """
        discovery = await self.get_discovery()
        issuer = discovery.issuer
        if not issuer:
            raise RuntimeError("Discovery document missing issuer")
        return issuer

    async def _fetch_discovery(self, force: bool = False) -> CachedDiscovery:
        """Fetch OIDC discovery document from the identity provider."""
        async with self._lock:
            # Double-check after acquiring lock
            if not force and self._cache is not None and not self._cache.is_expired():
                return self._cache

            logger.info("Fetching OIDC discovery from %s", self._discovery_url)
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        self._discovery_url,  # type: ignore[arg-type]
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as resp:
                        if resp.status != 200:
                            error_text = await resp.text()
                            logger.error(
                                "OIDC discovery fetch failed: %s %s", resp.status, error_text)
                            raise RuntimeError(
                                f"Failed to fetch OIDC discovery: {resp.status}"
                            )

                        document = await resp.json()

                # Validate required fields
                if "jwks_uri" not in document:
                    raise RuntimeError("OIDC discovery missing jwks_uri")
                if "issuer" not in document:
                    raise RuntimeError("OIDC discovery missing issuer")

                self._cache = CachedDiscovery(
                    document=document,
                    fetched_at=time.time(),
                    ttl_seconds=self._cache_ttl,
                )

                logger.info(
                    "OIDC discovery loaded: issuer=%s, ", document.get('issuer'))
                return self._cache

            except TimeoutError as exc:
                logger.error("OIDC discovery fetch timed out")
                raise RuntimeError("OIDC discovery fetch timed out") from exc
            except aiohttp.ClientError as e:
                logger.error("OIDC discovery fetch client error: %s", e, exc_info=True)
                raise RuntimeError(f"OIDC discovery fetch failed: {e}") from e

    def clear_cache(self) -> None:
        """Clear the discovery cache (useful for testing)."""
        self._cache = None
