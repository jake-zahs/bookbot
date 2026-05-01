"""
tests/unit/test_feature_flags.py
Unit tests for FeatureFlagClient: cache TTL, refresh, is_enabled, get_config,
and graceful failure on App Configuration errors.
"""
from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

# Pre-seed BOOKBOT_* env vars so any transitive get_settings() call succeeds.
os.environ.setdefault("BOOKBOT_AZURE_KEY_VAULT_URL", "https://kv.example/")
os.environ.setdefault(
    "BOOKBOT_AZURE_SERVICE_BUS_NAMESPACE", "sb-test.servicebus.windows.net"
)
os.environ.setdefault("BOOKBOT_AZURE_STORAGE_ACCOUNT_NAME", "stbookbottest")
os.environ.setdefault(
    "BOOKBOT_AZURE_APP_CONFIG_ENDPOINT", "https://appcs-test.azconfig.io"
)
os.environ.setdefault(
    "BOOKBOT_AZURE_POSTGRES_HOST", "psql-test.postgres.database.azure.com"
)
os.environ.setdefault("BOOKBOT_AZURE_POSTGRES_USER", "tester@example.com")

from bookbot_core.feature_flags import (  # noqa: E402
    _CACHE_TTL_SECONDS,
    _CONFIG_PREFIX,
    _FLAG_PREFIX,
    FeatureFlagClient,
)


def _make_setting(key: str, value: str):
    """Build a minimal stand-in for an AzureAppConfiguration setting."""
    s = MagicMock()
    s.key = key
    s.value = value
    return s


def _make_app_config_client(flag_settings=None, config_settings=None):
    """
    Build a mock AzureAppConfigurationClient whose list_configuration_settings
    returns flag results when called with the flag prefix and config results
    otherwise.
    """
    flag_settings = flag_settings or []
    config_settings = config_settings or []

    def _list(key_filter: str = ""):
        if key_filter.startswith(_FLAG_PREFIX):
            return iter(flag_settings)
        return iter(config_settings)

    client = MagicMock()
    client.list_configuration_settings.side_effect = _list
    return client


# ── _refresh / cache ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_refresh_populates_cache():
    flag = _make_setting(
        f"{_FLAG_PREFIX}bookbot.enable-auto-write",
        '{"id": "bookbot.enable-auto-write", "enabled": true}',
    )
    cfg = _make_setting(f"{_CONFIG_PREFIX}max_tokens", "4096")
    app_config = _make_app_config_client([flag], [cfg])

    client = FeatureFlagClient(app_config)
    await client._refresh()

    assert f"{_FLAG_PREFIX}bookbot.enable-auto-write" in client._cache
    assert client._cache[f"{_FLAG_PREFIX}bookbot.enable-auto-write"]["enabled"] is True
    assert client._cache[f"{_CONFIG_PREFIX}max_tokens"] == "4096"


@pytest.mark.asyncio
async def test_refresh_handles_invalid_json():
    """A flag with non-JSON value falls back to an empty dict, not a crash."""
    bad_flag = _make_setting(f"{_FLAG_PREFIX}bookbot.broken", "not json {{{")
    app_config = _make_app_config_client([bad_flag], [])

    client = FeatureFlagClient(app_config)
    await client._refresh()

    assert client._cache[f"{_FLAG_PREFIX}bookbot.broken"] == {}


@pytest.mark.asyncio
async def test_refresh_handles_none_value():
    """A setting whose .value is None should not crash JSON parsing."""
    null_flag = _make_setting(f"{_FLAG_PREFIX}bookbot.empty", None)
    app_config = _make_app_config_client([null_flag], [])

    client = FeatureFlagClient(app_config)
    await client._refresh()

    # None -> "{}" fallback -> empty dict
    assert client._cache[f"{_FLAG_PREFIX}bookbot.empty"] == {}


@pytest.mark.asyncio
async def test_refresh_swallows_exception_and_keeps_stale_cache():
    """If App Configuration raises, the existing cache should be preserved."""
    app_config = MagicMock()
    app_config.list_configuration_settings.side_effect = RuntimeError("boom")

    client = FeatureFlagClient(app_config)
    client._cache = {"existing": "value"}
    client._cache_time = 12345.0

    await client._refresh()  # should NOT raise

    assert client._cache == {"existing": "value"}


# ── is_enabled ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_is_enabled_true_when_flag_enabled():
    flag = _make_setting(
        f"{_FLAG_PREFIX}bookbot.feature-x",
        '{"enabled": true}',
    )
    client = FeatureFlagClient(_make_app_config_client([flag], []))
    await client._refresh()

    assert await client.is_enabled("bookbot.feature-x") is True


@pytest.mark.asyncio
async def test_is_enabled_false_when_flag_disabled():
    flag = _make_setting(
        f"{_FLAG_PREFIX}bookbot.feature-x",
        '{"enabled": false}',
    )
    client = FeatureFlagClient(_make_app_config_client([flag], []))
    await client._refresh()

    assert await client.is_enabled("bookbot.feature-x") is False


@pytest.mark.asyncio
async def test_is_enabled_false_when_flag_missing():
    """Unknown flag → log warning and return False (fail closed)."""
    client = FeatureFlagClient(_make_app_config_client([], []))
    await client._refresh()

    assert await client.is_enabled("bookbot.unknown") is False


@pytest.mark.asyncio
async def test_is_enabled_false_when_enabled_key_absent():
    """Flag entry missing the 'enabled' key defaults to False."""
    flag = _make_setting(
        f"{_FLAG_PREFIX}bookbot.weird",
        '{"id": "bookbot.weird"}',
    )
    client = FeatureFlagClient(_make_app_config_client([flag], []))
    await client._refresh()

    assert await client.is_enabled("bookbot.weird") is False


# ── get_config ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_config_returns_value():
    cfg = _make_setting(f"{_CONFIG_PREFIX}claude_model", "claude-sonnet-4")
    client = FeatureFlagClient(_make_app_config_client([], [cfg]))
    await client._refresh()

    assert await client.get_config("claude_model") == "claude-sonnet-4"


@pytest.mark.asyncio
async def test_get_config_returns_default_when_missing():
    client = FeatureFlagClient(_make_app_config_client([], []))
    await client._refresh()

    assert await client.get_config("missing_key", default="fallback") == "fallback"


@pytest.mark.asyncio
async def test_get_config_default_is_none_by_default():
    client = FeatureFlagClient(_make_app_config_client([], []))
    await client._refresh()

    assert await client.get_config("missing_key") is None


# ── _maybe_refresh / TTL ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_maybe_refresh_skips_when_within_ttl():
    """If cache_time is recent, _refresh should not be called again."""
    client = FeatureFlagClient(_make_app_config_client([], []))
    await client._refresh()
    initial_call_count = client._client.list_configuration_settings.call_count

    # Right after a refresh, _maybe_refresh should be a no-op.
    await client._maybe_refresh()

    assert client._client.list_configuration_settings.call_count == initial_call_count


@pytest.mark.asyncio
async def test_maybe_refresh_triggers_when_ttl_expired():
    client = FeatureFlagClient(_make_app_config_client([], []))
    await client._refresh()
    pre_refresh_count = client._client.list_configuration_settings.call_count

    # Force the cache to look stale.
    client._cache_time = 0.0

    with patch(
        "bookbot_core.feature_flags.time.monotonic",
        return_value=_CACHE_TTL_SECONDS + 100,
    ):
        await client._maybe_refresh()

    assert client._client.list_configuration_settings.call_count > pre_refresh_count


# ── create() classmethod ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_builds_client_from_settings():
    """create() should construct an AzureAppConfigurationClient and refresh."""
    fake_settings = MagicMock()
    fake_settings.azure_app_config_endpoint = "https://appcs-test.azconfig.io"

    fake_app_config = _make_app_config_client([], [])

    with patch(
        "bookbot_core.feature_flags.get_settings", return_value=fake_settings
    ), patch(
        "bookbot_core.feature_flags.DefaultAzureCredential", return_value=MagicMock()
    ), patch(
        "bookbot_core.feature_flags.AzureAppConfigurationClient",
        return_value=fake_app_config,
    ):
        client = await FeatureFlagClient.create()

    assert isinstance(client, FeatureFlagClient)
    # Refresh was called inside create()
    assert fake_app_config.list_configuration_settings.called
