"""Unit tests for mozaiksai.core.startup.validation.

Tests run_startup_checks, _can_resolve_api_key, and StartupConfigError
without any network calls, MongoDB, or live Key Vault endpoints.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest

from mozaiksai.core.secrets import SecretResolutionError
from mozaiksai.core.startup.validation import (
    StartupConfigError,
    _can_resolve_api_key,
    run_startup_checks,
)

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_llm_provider_env(monkeypatch, tmp_path):
    """Keep readiness checks independent of developer credentials and cloud policy."""
    for name in (
        "LLM_PRIMARY_API_TYPE", "LLM_PRIMARY_API_KEY", "LLM_FALLBACK_API_KEYS",
        "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "openai")
    policy = tmp_path / "secrets.yaml"
    policy.write_text("version: 1\nprovider: {type: env}\nsecrets: []\n")
    monkeypatch.setenv("MOZAIKS_SECRETS_CONFIG_PATH", str(policy))


# ---------------------------------------------------------------------------
# Shared test helpers
# ---------------------------------------------------------------------------

class _MockPingClient:
    """Minimal MongoDB client stub whose admin.command("ping") succeeds."""
    class _Admin:
        async def command(self, cmd: str):
            return {"ok": 1}
    admin = _Admin()


class _FailingPingClient:
    """Minimal MongoDB client stub whose admin.command("ping") raises."""
    class _Admin:
        async def command(self, cmd: str):
            raise ConnectionError("MongoDB not reachable in test")
    admin = _Admin()


# ---------------------------------------------------------------------------
# _can_resolve_api_key
# ---------------------------------------------------------------------------


class TestCanResolveApiKey:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["warn", "strict"])
    async def test_unknown_provider_is_a_configuration_error_before_key_lookup(self, monkeypatch, mode):
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", mode)
        monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "unrecognised")
        monkeypatch.setattr(
            "mozaiksai.core.startup.validation.resolve_model_api_key",
            lambda *_: pytest.fail("Unknown provider reached key lookup"),
        )
        with pytest.raises(StartupConfigError, match="LLM_PRIMARY_API_TYPE"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    def test_default_provider_needs_only_gemini_key(self, monkeypatch):
        monkeypatch.delenv("LLM_PRIMARY_API_TYPE")
        monkeypatch.setenv("GEMINI_API_KEY", "test-google-key")
        resolvable, key_names = _can_resolve_api_key()
        assert resolvable is True
        assert "GEMINI_API_KEY" in key_names
        assert "OPENAI_API_KEY" not in key_names

    def test_returns_true_when_env_set(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-1234")
        monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "openai")
        resolvable, _ = _can_resolve_api_key()
        assert resolvable is True

    def test_returns_false_when_env_empty(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "")
        monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "openai")
        with patch(
            "mozaiksai.core.secrets.resolve_secret", side_effect=SecretResolutionError("not found", env_name="TEST_KEY")
        ):
            resolvable, _ = _can_resolve_api_key()
            assert resolvable is False

    def test_returns_false_when_env_missing(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "openai")
        with patch(
            "mozaiksai.core.secrets.resolve_secret", side_effect=SecretResolutionError("not found", env_name="TEST_KEY")
        ):
            resolvable, _ = _can_resolve_api_key()
            assert resolvable is False

    def test_returns_true_when_key_vault_resolves(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "openai")
        # Patch the name in validation's namespace (imported by reference at module load)
        with patch(
            "mozaiksai.core.secrets.resolve_secret", return_value="sk-from-kv"
        ):
            resolvable, _ = _can_resolve_api_key()
            assert resolvable is True

    def test_returns_false_when_key_vault_returns_empty(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "openai")
        with patch("mozaiksai.core.secrets.resolve_secret", return_value=""):
            resolvable, _ = _can_resolve_api_key()
            assert resolvable is False

    def test_env_whitespace_only_treated_as_absent(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "   ")
        monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "openai")
        with patch(
            "mozaiksai.core.secrets.resolve_secret", side_effect=SecretResolutionError("not found", env_name="TEST_KEY")
        ):
            resolvable, _ = _can_resolve_api_key()
            assert resolvable is False

    def test_returns_true_for_gemini_key(self, monkeypatch):
        monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "google")
        monkeypatch.setenv("GEMINI_API_KEY", "AIza-test-1234")
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        resolvable, key_name = _can_resolve_api_key()
        assert resolvable is True
        assert "GEMINI_API_KEY" in key_name

    def test_returns_false_when_gemini_key_missing(self, monkeypatch):
        monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "google")
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        resolvable, key_name = _can_resolve_api_key()
        assert resolvable is False
        assert "GEMINI_API_KEY" in key_name

    def test_returns_true_for_anthropic_key(self, monkeypatch):
        monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "anthropic")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-1234")
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        resolvable, key_name = _can_resolve_api_key()
        assert resolvable is True
        assert "ANTHROPIC_API_KEY" in key_name


# ---------------------------------------------------------------------------
# run_startup_checks — warn mode (default)
# ---------------------------------------------------------------------------


class TestRunStartupChecksWarnMode:
    @pytest.mark.asyncio
    async def test_passes_when_api_key_in_env(self, monkeypatch, caplog):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with caplog.at_level(logging.INFO, logger="mozaiksai.startup.validation"):
            warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert warnings == []
        ok_records = [r for r in caplog.records if "STARTUP_CHECKS_PASSED" in r.getMessage()]
        assert ok_records

    @pytest.mark.asyncio
    async def test_warns_when_api_key_missing_and_no_mongo_config(self, monkeypatch, caplog):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with (
            patch(
                "mozaiksai.core.secrets.resolve_secret",
                side_effect=SecretResolutionError("not found", env_name="TEST_KEY"),
            ),
            patch(
                "mozaiksai.core.startup.validation._has_mongo_llm_config",
                new_callable=AsyncMock,
                return_value=False,
            ),
            caplog.at_level(logging.WARNING, logger="mozaiksai.startup.validation"),
        ):
            warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert len(warnings) == 1
        assert "OPENAI_API_KEY" in warnings[0]
        warn_records = [r for r in caplog.records if "STARTUP_CHECK_FAILED" in r.getMessage()]
        assert warn_records
        assert warn_records[0].levelno == logging.WARNING

    @pytest.mark.asyncio
    async def test_passes_when_llm_config_in_mongo(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with (
            patch(
                "mozaiksai.core.secrets.resolve_secret",
                side_effect=SecretResolutionError("not found", env_name="TEST_KEY"),
            ),
            patch(
                "mozaiksai.core.startup.validation._has_mongo_llm_config",
                new_callable=AsyncMock,
                return_value=True,
            ),
        ):
            warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert warnings == []

    @pytest.mark.asyncio
    async def test_warns_when_workflows_path_missing(self, monkeypatch, tmp_path, caplog):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(tmp_path / "nonexistent"))
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)

        with caplog.at_level(logging.WARNING, logger="mozaiksai.startup.validation"):
            warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert len(warnings) == 1
        assert "MOZAIKS_WORKFLOWS_PATH" in warnings[0]

    @pytest.mark.asyncio
    async def test_passes_when_workflows_path_exists(self, monkeypatch, tmp_path):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(tmp_path))
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert warnings == []

    @pytest.mark.asyncio
    async def test_skips_workflows_path_check_when_not_set(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert warnings == []

    @pytest.mark.asyncio
    async def test_returns_multiple_warnings_when_llm_and_workflows_fail(self, monkeypatch, tmp_path):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(tmp_path / "nonexistent"))
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)

        with (
            patch(
                "mozaiksai.core.secrets.resolve_secret",
                side_effect=SecretResolutionError("not found", env_name="TEST_KEY"),
            ),
            patch(
                "mozaiksai.core.startup.validation._has_mongo_llm_config",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert len(warnings) == 2

    @pytest.mark.asyncio
    async def test_does_not_raise_in_warn_mode_when_api_key_missing(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "warn")
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with (
            patch(
                "mozaiksai.core.secrets.resolve_secret",
                side_effect=SecretResolutionError("not found", env_name="TEST_KEY"),
            ),
            patch(
                "mozaiksai.core.startup.validation._has_mongo_llm_config",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            # Must not raise
            warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert len(warnings) == 1


# ---------------------------------------------------------------------------
# run_startup_checks — MongoDB reachability check
# ---------------------------------------------------------------------------


class TestRunStartupChecksMongoCheck:
    @pytest.mark.asyncio
    async def test_pings_mongo_when_uri_resolves_without_environment(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.delenv("MONGO_URI", raising=False)
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)
        with (
            patch("mozaiksai.core.startup.validation.resolve_secret", return_value="mongodb://selected-app") as resolver,
            patch("mozaiksai.core.startup.validation._ping_mongo", new_callable=AsyncMock) as ping,
        ):
            client = _MockPingClient()
            assert await run_startup_checks(_mongo_client=client) == []
        resolver.assert_called_once_with("MONGO_URI")
        ping.assert_awaited_once_with(client)

    @pytest.mark.asyncio
    async def test_warns_when_mongo_uri_not_set(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("MONGO_URI", raising=False)
        monkeypatch.delenv("MONGODB_URI", raising=False)
        monkeypatch.delenv("MONGO_URL", raising=False)
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with patch(
            "mozaiksai.core.startup.validation.resolve_secret",
            side_effect=SecretResolutionError("not found", env_name="TEST_KEY"),
        ):
            warnings = await run_startup_checks()

        assert len(warnings) == 1
        assert "MONGO_URI" in warnings[0]

    @pytest.mark.asyncio
    async def test_warns_when_mongo_not_reachable(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_FailingPingClient())

        assert len(warnings) == 1
        assert "MongoDB" in warnings[0]

    @pytest.mark.asyncio
    async def test_passes_when_mongo_reachable(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert warnings == []

    @pytest.mark.asyncio
    async def test_strict_raises_when_mongo_uri_missing(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.delenv("MONGO_URI", raising=False)
        monkeypatch.delenv("MONGODB_URI", raising=False)
        monkeypatch.delenv("MONGO_URL", raising=False)
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with (
            patch(
                "mozaiksai.core.startup.validation.resolve_secret",
                side_effect=SecretResolutionError("not found", env_name="TEST_KEY"),
            ),
            pytest.raises(StartupConfigError) as exc_info,
        ):
            await run_startup_checks()

        assert "MONGO_URI" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_strict_raises_when_mongo_unreachable(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with pytest.raises(StartupConfigError) as exc_info:
            await run_startup_checks(_mongo_client=_FailingPingClient())

        assert "MongoDB" in str(exc_info.value)


# ---------------------------------------------------------------------------
# run_startup_checks — strict mode
# ---------------------------------------------------------------------------


class TestRunStartupChecksStrictMode:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["warn", "strict"])
    @pytest.mark.parametrize("invalid", ["missing", "malformed", "wrong_shape"])
    async def test_invalid_selected_secret_contract_is_fatal(self, mode, invalid, monkeypatch, tmp_path):
        policy = tmp_path / "invalid-secrets.yaml"
        if invalid == "malformed":
            policy.write_text("secrets: [private-test-value")
        elif invalid == "wrong_shape":
            policy.write_text("version: 1\nsecrets: [private-test-value]\n")
        monkeypatch.setenv("MOZAIKS_SECRETS_CONFIG_PATH", str(policy))
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", mode)
        monkeypatch.setenv("OPENAI_API_KEY", "available-key")
        with pytest.raises(StartupConfigError, match="Secret configuration is invalid") as error:
            await run_startup_checks(_mongo_client=_MockPingClient())
        assert "private-test-value" not in str(error.value)

    @pytest.mark.asyncio
    async def test_keyless_ollama_does_not_require_other_provider_keys(self, monkeypatch):
        monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "ollama")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)
        assert await run_startup_checks(_mongo_client=_MockPingClient()) == []

    @pytest.mark.asyncio
    async def test_raises_in_strict_mode_when_api_key_missing(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with (
            patch(
                "mozaiksai.core.secrets.resolve_secret",
                side_effect=SecretResolutionError("not found", env_name="TEST_KEY"),
            ),
            patch(
                "mozaiksai.core.startup.validation._has_mongo_llm_config",
                new_callable=AsyncMock,
                return_value=False,
            ),
            pytest.raises(StartupConfigError),
        ):
            await run_startup_checks()

    @pytest.mark.asyncio
    async def test_strict_mode_passes_when_api_key_present(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert warnings == []

    @pytest.mark.asyncio
    async def test_strict_mode_error_message_mentions_api_key(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with (
            patch(
                "mozaiksai.core.secrets.resolve_secret",
                side_effect=SecretResolutionError("not found", env_name="TEST_KEY"),
            ),
            patch(
                "mozaiksai.core.startup.validation._has_mongo_llm_config",
                new_callable=AsyncMock,
                return_value=False,
            ),
            pytest.raises(StartupConfigError) as exc_info,
        ):
            await run_startup_checks()

        assert "OPENAI_API_KEY" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Structured log fields
# ---------------------------------------------------------------------------


class TestStartupValidationLogFields:
    @pytest.mark.asyncio
    async def test_ok_record_has_check_field(self, monkeypatch, caplog):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with caplog.at_level(logging.INFO, logger="mozaiksai.startup.validation"):
            await run_startup_checks(_mongo_client=_MockPingClient())

        ok_records = [
            r for r in caplog.records if r.__dict__.get("check") == "llm_api_key"
        ]
        assert ok_records
        assert ok_records[0].__dict__.get("source") == "selected_provider"

    @pytest.mark.asyncio
    async def test_fail_record_has_check_field(self, monkeypatch, caplog):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with (
            patch(
                "mozaiksai.core.secrets.resolve_secret",
                side_effect=SecretResolutionError("not found", env_name="TEST_KEY"),
            ),
            patch(
                "mozaiksai.core.startup.validation._has_mongo_llm_config",
                new_callable=AsyncMock,
                return_value=False,
            ),
            caplog.at_level(logging.WARNING, logger="mozaiksai.startup.validation"),
        ):
            await run_startup_checks(_mongo_client=_MockPingClient())

        fail_records = [
            r for r in caplog.records if r.__dict__.get("check") == "llm_api_key"
        ]
        assert fail_records
        assert fail_records[0].levelno == logging.WARNING

    @pytest.mark.asyncio
    async def test_summary_record_has_failure_count(self, monkeypatch, caplog):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with caplog.at_level(logging.INFO, logger="mozaiksai.startup.validation"):
            await run_startup_checks(_mongo_client=_MockPingClient())

        summary = [r for r in caplog.records if r.__dict__.get("check") == "summary"]
        assert summary
        assert summary[0].__dict__["failure_count"] == 0


# ---------------------------------------------------------------------------
# INTERNAL_API_KEY check
# ---------------------------------------------------------------------------


class TestInternalApiKeyCheck:
    @pytest.mark.asyncio
    async def test_warns_when_internal_api_key_not_set(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.delenv("INTERNAL_API_KEY", raising=False)
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert len(warnings) == 1
        assert "INTERNAL_API_KEY" in warnings[0]

    @pytest.mark.asyncio
    async def test_no_warning_when_internal_api_key_set(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "strong-random-api-key-1234567890ab")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert warnings == []

    @pytest.mark.asyncio
    async def test_internal_api_key_check_does_not_raise_in_strict_mode(self, monkeypatch):
        """INTERNAL_API_KEY absence is a warning, not a strict-mode error."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.delenv("INTERNAL_API_KEY", raising=False)
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        # Must not raise even in strict mode — internal key is defense-in-depth
        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert any("INTERNAL_API_KEY" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_warns_when_internal_api_key_too_short(self, monkeypatch):
        """Warn when INTERNAL_API_KEY is set but shorter than 32 chars."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "short-key")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert len(warnings) == 1
        assert "INTERNAL_API_KEY" in warnings[0]
        assert "too short" in warnings[0]


# ---------------------------------------------------------------------------
# Upload storage writability check
# ---------------------------------------------------------------------------


class TestUploadStorageDirCheck:
    @pytest.mark.asyncio
    async def test_no_warning_when_upload_dir_not_set(self, monkeypatch, tmp_path):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("UPLOAD_STORAGE_DIR", raising=False)
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert warnings == []

    @pytest.mark.asyncio
    async def test_no_warning_when_upload_dir_exists_and_writable(self, monkeypatch, tmp_path):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("UPLOAD_STORAGE_DIR", str(tmp_path))
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert warnings == []

    @pytest.mark.asyncio
    async def test_no_warning_when_upload_dir_does_not_exist_yet(self, monkeypatch, tmp_path):
        """Non-existent upload dir is allowed — created on first upload."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("UPLOAD_STORAGE_DIR", str(tmp_path / "nonexistent_uploads"))
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        # Non-existent dir is not warned about — it gets created on first upload
        assert not any("UPLOAD_STORAGE_DIR" in w for w in warnings)


# ---------------------------------------------------------------------------
# AUTH_ENABLED in production check
# ---------------------------------------------------------------------------


def _isolate_environment_declaration(monkeypatch) -> None:
    """Clear ENVIRONMENT so a test's explicit ENV is the only declaration.

    ENV and ENVIRONMENT must agree; a developer .env commonly sets
    ENVIRONMENT=development, which would conflict with a test declaring
    ENV=production and (correctly) fail configuration.
    """
    monkeypatch.delenv("ENVIRONMENT", raising=False)


def _configure_valid_jwt_provider(monkeypatch) -> None:
    """Give tests that enable auth a fully configured jwt provider.

    AUTH_ENABLED=true now fails closed at startup unless the configured
    provider can validate tokens, so non-auth-focused checks configure a
    valid provider explicitly. The adapter cache is reset so the adapter reads
    the monkeypatched environment instead of a previously cached adapter.
    """
    from mozaiksai.core.auth.adapters.registry import reset_auth_adapter

    monkeypatch.setenv("AUTH_PROVIDER", "jwt")
    monkeypatch.setenv("AUTH_JWKS_URL", "https://example.com/.well-known/jwks.json")
    monkeypatch.setenv("AUTH_ISSUER", "https://example.com")
    monkeypatch.setenv("AUTH_AUDIENCE", "example-api")
    reset_auth_adapter()


class TestAuthEnabledCheck:
    @pytest.mark.asyncio
    async def test_fatal_when_auth_disabled_in_production(self, monkeypatch):
        """Explicit no-auth in a protected environment aborts startup — not a warning."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("ENV", "production")
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.setenv("AUTH_ENABLED", "false")
        monkeypatch.delenv("AUTH_PROVIDER", raising=False)
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with pytest.raises(StartupConfigError, match="not permitted in the 'production'"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_no_warning_when_auth_disabled_in_development(self, monkeypatch):
        """AUTH_ENABLED=false is expected in dev — no warning."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("ENV", "development")
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.setenv("AUTH_ENABLED", "false")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("AUTH_ENABLED" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_no_warning_when_auth_enabled_in_production(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("ENV", "production")
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.setenv("AUTH_ENABLED", "true")
        _configure_valid_jwt_provider(monkeypatch)
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("AUTH_ENABLED" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_strict_raises_when_auth_disabled_in_production(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("ENV", "production")
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.setenv("AUTH_ENABLED", "false")
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        with pytest.raises(StartupConfigError, match="AUTH_ENABLED"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_no_warning_when_env_unset(self, monkeypatch):
        """When ENV is not set, no auth warning should fire (not in production)."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.delenv("ENV", raising=False)
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        monkeypatch.setenv("AUTH_ENABLED", "false")
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("AUTH_ENABLED" in w for w in warnings)


# ---------------------------------------------------------------------------
# Auth provider configured in production check
# ---------------------------------------------------------------------------


class TestAuthProviderCheck:
    """run_startup_checks fails closed when explicitly enabled auth cannot resolve its provider."""

    @pytest.fixture(autouse=True)
    def _fresh_auth_caches(self):
        from mozaiksai.core.auth.adapters.registry import reset_auth_adapter

        reset_auth_adapter()
        yield
        reset_auth_adapter()

    def _base_env(self, monkeypatch) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("AUTH_ENABLED", "true")
        monkeypatch.setenv("ENV", "production")
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)
        monkeypatch.delenv("AUTH_PROVIDER", raising=False)
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("KEYCLOAK_URL", raising=False)
        monkeypatch.delenv("KEYCLOAK_REALM", raising=False)
        monkeypatch.delenv("KEYCLOAK_CLIENT_ID", raising=False)
        monkeypatch.delenv("AUTH_JWKS_URL", raising=False)
        monkeypatch.delenv("AUTH_ISSUER", raising=False)
        monkeypatch.delenv("AUTH_AUDIENCE", raising=False)
        monkeypatch.delenv("MOZAIKS_OIDC_AUTHORITY", raising=False)
        monkeypatch.delenv("MOZAIKS_OIDC_DISCOVERY_URL", raising=False)

    @pytest.mark.asyncio
    async def test_fatal_in_production_when_auth_enabled_but_no_provider(self, monkeypatch):
        """AUTH_ENABLED=true with no provider is fatal — no silent demo-mode fallback."""
        self._base_env(monkeypatch)

        with pytest.raises(StartupConfigError, match="no authentication provider"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_fatal_when_explicit_provider_set_but_unconfigured(self, monkeypatch):
        """AUTH_PROVIDER=jwt without JWKS/issuer/discovery config cannot validate tokens → fatal."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("AUTH_PROVIDER", "jwt")
        monkeypatch.setenv("AUTH_AUDIENCE", "example-api")

        with pytest.raises(StartupConfigError, match="not fully configured"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_no_warning_when_explicit_auth_provider_set_and_configured(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("AUTH_PROVIDER", "jwt")
        monkeypatch.setenv("AUTH_JWKS_URL", "https://example.com/.well-known/jwks.json")
        monkeypatch.setenv("AUTH_ISSUER", "https://example.com")
        monkeypatch.setenv("AUTH_AUDIENCE", "example-api")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("auth provider" in w.lower() for w in warnings)

    @pytest.mark.asyncio
    async def test_fatal_on_unknown_auth_provider_name(self, monkeypatch):
        """A typo'd AUTH_PROVIDER value must fail startup, not fall back."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("AUTH_PROVIDER", "supabsae")

        with pytest.raises(StartupConfigError, match="Unknown auth provider"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_fatal_on_auth_enabled_true_with_provider_none(self, monkeypatch):
        """AUTH_ENABLED=true + AUTH_PROVIDER=none is a contradiction → fatal."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("AUTH_PROVIDER", "none")

        with pytest.raises(StartupConfigError, match="conflicts"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_fatal_on_unrecognized_auth_enabled_value(self, monkeypatch):
        """A typo'd AUTH_ENABLED value must never silently disable auth."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("AUTH_ENABLED", "tru")

        with pytest.raises(StartupConfigError, match="Unrecognized AUTH_ENABLED"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_no_warning_when_supabase_url_configured(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("auth provider" in w.lower() for w in warnings)

    @pytest.mark.asyncio
    async def test_no_warning_when_keycloak_configured(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("KEYCLOAK_URL", "https://keycloak.example.com")
        monkeypatch.setenv("KEYCLOAK_REALM", "myrealm")
        monkeypatch.setenv("KEYCLOAK_CLIENT_ID", "my-app")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("auth provider" in w.lower() for w in warnings)

    @pytest.mark.asyncio
    async def test_no_warning_when_jwt_configured(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("AUTH_JWKS_URL", "https://example.com/.well-known/jwks.json")
        monkeypatch.setenv("AUTH_ISSUER", "https://example.com")
        monkeypatch.setenv("AUTH_AUDIENCE", "example-api")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("auth provider" in w.lower() for w in warnings)

    @pytest.mark.asyncio
    async def test_no_warning_when_oidc_authority_configured(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("MOZAIKS_OIDC_AUTHORITY", "https://login.example.com")
        monkeypatch.setenv("AUTH_AUDIENCE", "example-api")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("auth provider" in w.lower() for w in warnings)

    @pytest.mark.asyncio
    async def test_no_warning_when_oidc_discovery_url_configured(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv(
            "MOZAIKS_OIDC_DISCOVERY_URL",
            "https://login.example.com/.well-known/openid-configuration",
        )
        monkeypatch.setenv("AUTH_AUDIENCE", "example-api")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("auth provider" in w.lower() for w in warnings)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("environment", ["production", "development"])
    @pytest.mark.parametrize(
        "jwt_env",
        [
            {"AUTH_PROVIDER": "jwt", "MOZAIKS_OIDC_AUTHORITY": "https://login.example.com"},
            {"MOZAIKS_OIDC_AUTHORITY": "https://login.example.com"},
            {
                "AUTH_JWKS_URL": "https://example.com/.well-known/jwks.json",
                "AUTH_ISSUER": "https://example.com",
            },
            {
                "MOZAIKS_OIDC_AUTHORITY": "https://login.example.com",
                "AUTH_AUDIENCE": "   ",
            },
        ],
        ids=["explicit-jwt", "oidc-authority", "jwks-issuer", "blank-audience"],
    )
    async def test_fatal_when_jwt_enabled_without_audience(
        self, monkeypatch, environment, jwt_env
    ):
        """Issue #523: JWT auth with an empty AUTH_AUDIENCE refuses to start in
        every environment, and the error names the variable to set."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", environment)
        for name, value in jwt_env.items():
            monkeypatch.setenv(name, value)

        with pytest.raises(StartupConfigError) as exc_info:
            await run_startup_checks(_mongo_client=_MockPingClient())

        message = str(exc_info.value)
        assert "AUTH_AUDIENCE is required when 'jwt' authentication is enabled" in message
        assert "Set AUTH_AUDIENCE to the audience" in message

    @pytest.mark.asyncio
    async def test_fatal_when_keycloak_enabled_without_client_id(self, monkeypatch):
        """The Keycloak adapter's audience is KEYCLOAK_CLIENT_ID: same rule."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("KEYCLOAK_URL", "https://keycloak.example.com")
        monkeypatch.setenv("KEYCLOAK_REALM", "myrealm")

        with pytest.raises(StartupConfigError) as exc_info:
            await run_startup_checks(_mongo_client=_MockPingClient())

        assert (
            "KEYCLOAK_CLIENT_ID is required when 'keycloak' authentication is enabled"
            in str(exc_info.value)
        )

    @pytest.mark.asyncio
    async def test_auth_disabled_development_boots_without_audience(self, monkeypatch):
        """Explicit local no-auth is unaffected by the audience requirement."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", "development")
        monkeypatch.setenv("AUTH_ENABLED", "false")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("AUTH_AUDIENCE" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_fatal_in_development_when_auth_enabled_but_no_provider(self, monkeypatch):
        """Explicit AUTH_ENABLED=true fails closed in EVERY environment, not just production."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", "development")
        _isolate_environment_declaration(monkeypatch)

        with pytest.raises(StartupConfigError, match="no authentication provider"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_fatal_in_staging_when_auth_enabled_but_no_provider(self, monkeypatch):
        """Staging cannot boot into trusted bypass merely because provider config is missing."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", "staging")
        _isolate_environment_declaration(monkeypatch)

        with pytest.raises(StartupConfigError, match="no authentication provider"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_demo_mode_refuses_to_boot_when_auth_enabled_unset_and_nothing_configured(self, monkeypatch):
        """With AUTH_ENABLED unset and no auth env at all the host does not know
        whom to serve: it refuses and names the explicit choices."""
        self._base_env(monkeypatch)
        monkeypatch.delenv("AUTH_ENABLED", raising=False)
        monkeypatch.delenv("AUTH_ANON_ACCESS", raising=False)  # alone it is an explicit choice
        monkeypatch.setenv("ENV", "development")
        _isolate_environment_declaration(monkeypatch)

        with pytest.raises(StartupConfigError, match="Authentication is not configured. Choose one"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_explicit_auth_off_boots_in_development(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("AUTH_ENABLED", "false")
        monkeypatch.setenv("ENV", "development")
        _isolate_environment_declaration(monkeypatch)

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("authentication" in w.lower() for w in warnings)

    @pytest.mark.asyncio
    async def test_fatal_when_auth_explicitly_disabled_in_production(self, monkeypatch):
        """Explicit disable is a development contract only — fatal in protected envs."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("AUTH_ENABLED", "false")

        with pytest.raises(StartupConfigError, match="not permitted in the 'production'"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_strict_mode_also_raises_when_auth_enabled_but_no_provider(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")

        with pytest.raises(StartupConfigError, match="no authentication provider"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    async def test_fatal_when_env_unset_but_auth_explicitly_enabled(self, monkeypatch):
        """Fail-closed auth resolution does not depend on ENV at all."""
        self._base_env(monkeypatch)
        monkeypatch.delenv("ENV", raising=False)
        monkeypatch.delenv("ENVIRONMENT", raising=False)

        with pytest.raises(StartupConfigError, match="no authentication provider"):
            await run_startup_checks(_mongo_client=_MockPingClient())


# ---------------------------------------------------------------------------
# RATE_LIMIT_ENABLED check
# ---------------------------------------------------------------------------


class TestRateLimitEnabledCheck:
    """run_startup_checks warns when RATE_LIMIT_ENABLED=false in production."""

    def _base_env(self, monkeypatch) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("AUTH_ENABLED", "true")
        _configure_valid_jwt_provider(monkeypatch)
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)
        monkeypatch.delenv("REDIS_URL", raising=False)

    @pytest.mark.asyncio
    async def test_warns_when_rate_limit_disabled_in_production(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", "production")
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert any("RATE_LIMIT_ENABLED" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_no_warning_when_rate_limit_disabled_in_dev(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", "development")
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("RATE_LIMIT_ENABLED" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_no_warning_when_rate_limit_enabled_in_production(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", "production")
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("RATE_LIMIT_ENABLED" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_strict_raises_when_rate_limit_disabled_in_production(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", "production")
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")

        with pytest.raises(StartupConfigError, match="RATE_LIMIT_ENABLED"):
            await run_startup_checks(_mongo_client=_MockPingClient())


# ---------------------------------------------------------------------------
# Redis connectivity check
# ---------------------------------------------------------------------------


class TestRedisConnectivityCheck:
    """run_startup_checks warns when REDIS_URL is set but Redis is unreachable."""

    def _base_env(self, monkeypatch) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        monkeypatch.setenv("AUTH_ENABLED", "true")
        _configure_valid_jwt_provider(monkeypatch)
        monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
        monkeypatch.delenv("ENV", raising=False)
        monkeypatch.delenv("MOZAIKS_STARTUP_CHECKS", raising=False)
        monkeypatch.delenv("MOZAIKS_WORKFLOWS_PATH", raising=False)

    @pytest.mark.asyncio
    async def test_warns_when_redis_unreachable(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("REDIS_URL", "redis://localhost:6380")

        with patch(
            "mozaiksai.core.startup.validation.socket.create_connection",
            side_effect=ConnectionRefusedError("Connection refused"),
        ):
            warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert any("REDIS_URL" in w for w in warnings)
        assert any("not reachable" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_no_warning_when_redis_reachable(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.setenv("REDIS_URL", "redis://localhost:6379")

        mock_cm = patch(
            "mozaiksai.core.startup.validation.socket.create_connection",
        )
        with mock_cm as mock_conn:
            mock_conn.return_value.__enter__ = lambda s: s
            mock_conn.return_value.__exit__ = lambda s, *a: False
            warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert not any("REDIS_URL" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_no_check_when_redis_url_not_set(self, monkeypatch):
        self._base_env(monkeypatch)
        monkeypatch.delenv("REDIS_URL", raising=False)

        with patch(
            "mozaiksai.core.startup.validation.socket.create_connection",
            side_effect=AssertionError("Should not be called"),
        ):
            warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        # No Redis warnings should appear
        assert not any("REDIS_URL" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_redis_unreachable_does_not_raise_in_strict_mode(self, monkeypatch):
        """Redis failure is a warning only even in strict mode — in-memory fallback is functional."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("REDIS_URL", "redis://localhost:6380")
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "strict")

        with patch(
            "mozaiksai.core.startup.validation.socket.create_connection",
            side_effect=ConnectionRefusedError("Connection refused"),
        ):
            # Should not raise — Redis degradation is handled gracefully
            warnings = await run_startup_checks(_mongo_client=_MockPingClient())

        assert any("REDIS_URL" in w for w in warnings)


# ---------------------------------------------------------------------------
# Protected-environment startup matrix (D2)
# ---------------------------------------------------------------------------


class TestProtectedEnvironmentStartupMatrix:
    """Staging/production reject every form of no-auth operation at boot,
    independent of MOZAIKS_STARTUP_CHECKS mode."""

    @pytest.fixture(autouse=True)
    def _fresh_auth_caches(self):
        from mozaiksai.core.auth.adapters.registry import reset_auth_adapter

        reset_auth_adapter()
        yield
        reset_auth_adapter()

    def _base_env(self, monkeypatch) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("MONGO_URI", "mongodb://localhost:27017")
        monkeypatch.setenv("INTERNAL_API_KEY", "test-startup-api-key-long-enough")
        for var in (
            "MOZAIKS_STARTUP_CHECKS",
            "MOZAIKS_WORKFLOWS_PATH",
            "AUTH_ENABLED",
            "AUTH_PROVIDER",
            "SUPABASE_URL",
            "KEYCLOAK_URL",
            "KEYCLOAK_REALM",
            "KEYCLOAK_CLIENT_ID",
            "AUTH_JWKS_URL",
            "AUTH_ISSUER",
            "AUTH_AUDIENCE",
            "MOZAIKS_OIDC_AUTHORITY",
            "MOZAIKS_OIDC_DISCOVERY_URL",
            "ENV",
            "ENVIRONMENT",
        ):
            monkeypatch.delenv(var, raising=False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("environment", ["staging", "production"])
    @pytest.mark.parametrize("startup_mode", ["warn", "strict"])
    @pytest.mark.parametrize(
        "no_auth_env",
        [
            {"AUTH_ENABLED": "false"},
            {"AUTH_PROVIDER": "none"},
            {},  # implicit demo mode
        ],
    )
    async def test_protected_env_no_auth_boot_is_fatal(
        self, monkeypatch, environment, startup_mode, no_auth_env
    ):
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", environment)
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", startup_mode)
        for key, value in no_auth_env.items():
            monkeypatch.setenv(key, value)

        with pytest.raises(StartupConfigError, match="not permitted"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("environment", ["staging", "production"])
    async def test_protected_env_boots_with_configured_provider(self, monkeypatch, environment):
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", environment)
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.setenv("AUTH_ENABLED", "true")
        monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())
        assert not any("authentication configuration" in w.lower() for w in warnings)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "environment",
        ["staging-us", "prod-us", "production-east", "preview", "qa", "customer-prod"],
    )
    @pytest.mark.parametrize("startup_mode", ["warn", "strict"])
    @pytest.mark.parametrize(
        "no_auth_env",
        [
            {"AUTH_ENABLED": "false"},
            {"AUTH_PROVIDER": "none"},
            {},
        ],
    )
    async def test_unknown_env_no_auth_boot_is_fatal(
        self, monkeypatch, environment, startup_mode, no_auth_env
    ):
        """Regional/custom environment names never inherit development privilege."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", environment)
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", startup_mode)
        for key, value in no_auth_env.items():
            monkeypatch.setenv(key, value)

        with pytest.raises(StartupConfigError, match="not permitted"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("environment", ["staging-us", "prod-us", "preview"])
    async def test_unknown_env_boots_with_configured_provider(self, monkeypatch, environment):
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", environment)
        monkeypatch.setenv("AUTH_ENABLED", "true")
        monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())
        assert not any("authentication configuration" in w.lower() for w in warnings)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("startup_mode", ["warn", "strict"])
    async def test_conflicting_env_declarations_are_fatal(self, monkeypatch, startup_mode):
        """ENV and ENVIRONMENT disagreeing is a fatal configuration error."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", startup_mode)
        monkeypatch.setenv("ENV", "development")
        monkeypatch.setenv("ENVIRONMENT", "production")
        monkeypatch.setenv("AUTH_ENABLED", "false")

        with pytest.raises(StartupConfigError, match="Conflicting"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("deployed", ["production", "staging"])
    async def test_blank_env_does_not_mask_deployed_environment_at_startup(
        self, monkeypatch, deployed
    ):
        """A blank ENV must not let a deployed ENVIRONMENT boot unauthenticated."""
        self._base_env(monkeypatch)
        monkeypatch.setenv("ENV", "   ")
        monkeypatch.setenv("ENVIRONMENT", deployed)
        monkeypatch.setenv("AUTH_ENABLED", "false")

        with pytest.raises(StartupConfigError, match="not permitted"):
            await run_startup_checks(_mongo_client=_MockPingClient())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("environment", ["development", "test", ""])
    async def test_dev_and_test_envs_keep_explicit_no_auth_contract(self, monkeypatch, environment):
        self._base_env(monkeypatch)
        if environment:
            monkeypatch.setenv("ENV", environment)
        _isolate_environment_declaration(monkeypatch)
        monkeypatch.setenv("AUTH_ENABLED", "false")

        warnings = await run_startup_checks(_mongo_client=_MockPingClient())
        assert not any("authentication configuration" in w.lower() for w in warnings)
