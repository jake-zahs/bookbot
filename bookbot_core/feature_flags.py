"""
bookbot_core/feature_flags.py
Azure App Configuration feature flag client with 60-second TTL cache
and push-refresh support.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any

from azure.appconfiguration import AzureAppConfigurationClient
from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

from bookbot_core.config import get_settings
from bookbot_core.logging import get_logger

logger = get_logger(__name__)


def _get_credential():
    """Get credential targeting UAMI when AZURE_CLIENT_ID is set.
    Uses ManagedIdentityCredential directly (not DefaultAzureCredential chain)
    because DefaultAzureCredential is unreliable in Container Apps."""
    client_id = os.getenv("AZURE_CLIENT_ID")
    if client_id:
        return ManagedIdentityCredential(client_id=client_id)
    return DefaultAzureCredential()

_FLAG_PREFIX = ".appconfig.featureflag/"
_CONFIG_PREFIX = "bookbot:"
_CACHE_TTL_SECONDS = 60


class FeatureFlagClient:
    """
    Thread-safe, async-compatible feature flag client.

    Usage:
        client = await FeatureFlagClient.create()
        if await client.is_enabled("bookbot.enable-auto-write"):
            ...
    """

    def __init__(self, app_config_client: AzureAppConfigurationClient) -> None:
        self._client = app_config_client
        self._cache: dict[str, Any] = {}
        self._cache_time: float = 0.0
        self._lock = asyncio.Lock()

    @classmethod
    async def create(cls) -> FeatureFlagClient:
        settings = get_settings()
        credential = _get_credential()
        client = AzureAppConfigurationClient(
            base_url=settings.azure_app_config_endpoint,
            credential=credential,
        )
        instance = cls(client)
        await instance._refresh()
        return instance

    async def is_enabled(self, flag_name: str) -> bool:
        await self._maybe_refresh()
        key = f"{_FLAG_PREFIX}{flag_name}"
        entry = self._cache.get(key)
        if entry is None:
            logger.warning("feature_flag_not_found", flag=flag_name)
            return False
        return bool(entry.get("enabled", False))

    async def get_config(self, key: str, default: Any = None) -> Any:
        await self._maybe_refresh()
        full_key = f"{_CONFIG_PREFIX}{key}"
        return self._cache.get(full_key, default)

    async def _maybe_refresh(self) -> None:
        if time.monotonic() - self._cache_time > _CACHE_TTL_SECONDS:
            async with self._lock:
                if time.monotonic() - self._cache_time > _CACHE_TTL_SECONDS:
                    await self._refresh()

    async def _refresh(self) -> None:
        """Load all bookbot.* flags and config values from App Configuration."""
        import json
        new_cache: dict[str, Any] = {}
        try:
            # Feature flags
            for setting in self._client.list_configuration_settings(
                key_filter=f"{_FLAG_PREFIX}bookbot.*"
            ):
                try:
                    new_cache[setting.key] = json.loads(setting.value or "{}")
                except json.JSONDecodeError:
                    new_cache[setting.key] = {}

            # Config values
            for setting in self._client.list_configuration_settings(
                key_filter=f"{_CONFIG_PREFIX}*"
            ):
                new_cache[setting.key] = setting.value

            self._cache = new_cache
            self._cache_time = time.monotonic()
            logger.info("feature_flags_refreshed", count=len(new_cache))
        except Exception as exc:
            logger.error("feature_flag_refresh_failed", error=str(exc))
            # Keep stale cache rather than failing
