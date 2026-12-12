"""
JWKS (JSON Web Key Set) client with caching.

Fetches public keys from the identity provider for JWT signature validation.
The JWT adapter resolves the JWKS URL (explicit AUTH_JWKS_URL, or the OIDC
discovery document's jwks_uri) before constructing the client.
"""

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

from logs.logging_config import get_core_logger
from mozaiksai.core.auth.cache_ttl import (
    DEFAULT_JWKS_CACHE_TTL_SECONDS,
    cache_entry_is_expired,
)

logger = get_core_logger("auth.jwks")

# Canonical default lives in cache_ttl.py; aliased for local readability.
_DEFAULT_JWKS_CACHE_TTL = DEFAULT_JWKS_CACHE_TTL_SECONDS


@dataclass
class CachedJWKS:
    """Cached JWKS response with expiry."""

    keys: dict[str, Any]
    fetched_at: float
    ttl_seconds: int
    source_url: str  # Track which URL was used

    def is_expired(self) -> bool:
        return cache_entry_is_expired(self.fetched_at, self.ttl_seconds, now=time.time())


class JWKSClient:
    """
    Async JWKS client with in-memory caching.

    Thread-safe via asyncio.Lock.
    """

    def __init__(self, jwks_url: str, cache_ttl: int = _DEFAULT_JWKS_CACHE_TTL):
        """
        Initialize JWKS client.

        The client is bound to the JWKS URL and TTL it is constructed with for
        its whole lifetime and never reads the environment, so an auth
        adapter's lazily created client always matches the immutable
        configuration snapshot that identifies the adapter.

        Args:
            jwks_url: JWKS URL to fetch signing keys from.
            cache_ttl: Cache TTL in seconds.
        """
        self._jwks_url = jwks_url
        self._cache_ttl = cache_ttl
        self._cache: CachedJWKS | None = None
        self._lock = asyncio.Lock()
        self._keys_by_kid: dict[str, dict[str, Any]] = {}

    @property
    def cache_ttl_seconds(self) -> int:
        """The TTL this client was bound to at construction."""
        return self._cache_ttl

    async def get_signing_key(self, kid: str) -> dict[str, Any] | None:
        """
        Get signing key by key ID (kid).

        Fetches JWKS if not cached or expired.
        Returns the JWK dict or None if not found.
        """
        await self._ensure_keys_loaded()

        key = self._keys_by_kid.get(kid)
        if key:
            return key

        # Key not found - force refresh in case of key rotation
        logger.info("Key %s not found, forcing JWKS refresh", kid)
        await self._fetch_keys(force=True)
        return self._keys_by_kid.get(kid)

    async def _ensure_keys_loaded(self) -> None:
        """Load keys if not cached or expired."""
        if self._cache is None or self._cache.is_expired():
            await self._fetch_keys()

    async def _fetch_keys(self, force: bool = False) -> None:
        """Fetch JWKS from the identity provider."""
        async with self._lock:
            # Double-check after acquiring lock
            if not force and self._cache is not None and not self._cache.is_expired():
                return

            jwks_url = self._jwks_url
            logger.info("Fetching JWKS from %s", jwks_url)
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        jwks_url,
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as resp:
                        if resp.status != 200:
                            error_text = await resp.text()
                            logger.error("JWKS fetch failed: %s %s", resp.status, error_text)
                            raise RuntimeError(f"Failed to fetch JWKS: {resp.status}")

                        data = await resp.json()

                keys = data.get("keys", [])
                if not keys:
                    logger.warning("JWKS response contains no keys")

                # Index by kid
                self._keys_by_kid = {k["kid"]: k for k in keys if "kid" in k}
                self._cache = CachedJWKS(
                    keys=data,
                    fetched_at=time.time(),
                    ttl_seconds=self._cache_ttl,
                    source_url=jwks_url,
                )

                logger.info("Loaded %s signing keys from JWKS", len(self._keys_by_kid))

            except TimeoutError as exc:
                logger.error("JWKS fetch timed out")
                raise RuntimeError("JWKS fetch timed out") from exc
            except aiohttp.ClientError as e:
                logger.error("JWKS fetch client error: %s", e, exc_info=True)
                raise RuntimeError(f"JWKS fetch failed: {e}") from e

    def clear_cache(self) -> None:
        """Clear the JWKS cache (useful for testing)."""
        self._cache = None
        self._keys_by_kid = {}
