"""Operator settings behind Studio's fixed ``gemini`` and ``openai`` model ids.

No test contacts a provider: AG2 model configs are built and inspected only.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openai import Omit

from mozaiksai.core.session import studio_models
from mozaiksai.core.session.build_binding import RunBuildBinding, refinement_model_config
from mozaiksai.core.session.studio_models import (
    StudioModelConfigError,
    studio_model_spec,
    validate_studio_model_settings,
)

_SETTINGS = tuple(
    f"MOZAIKS_STUDIO_{model}_{name}"
    for model in ("GEMINI", "OPENAI")
    for name in ("MODEL", "LABEL", "USE_RESPONSES_API", "REASONING_EFFORT")
)
# The openai choice's default: GPT-6 Luna on the Responses API with medium effort.
_LUNA = {"api_type": "openai", "model": "gpt-6-luna", "use_responses_api": True, "reasoning": {"effort": "medium"}}


@pytest.fixture(autouse=True)
def _clear_studio_settings(monkeypatch):
    for name in (*_SETTINGS, "LLM_MAX_TOKENS", "LLM_GEMINI_THINKING_LEVEL", "LLM_STRUCTURED_OUTPUT_MODE"):
        monkeypatch.delenv(name, raising=False)


def _openai(monkeypatch, *, model: str | None = None, responses: str | None = None, effort: str | None = None):
    for name, value in (("MODEL", model), ("USE_RESPONSES_API", responses), ("REASONING_EFFORT", effort)):
        if value is not None:
            monkeypatch.setenv(f"MOZAIKS_STUDIO_OPENAI_{name}", value)


def test_defaults_without_settings():
    assert refinement_model_config("gemini") == {"api_type": "google", "model": "gemini-3.8-flash"}
    assert list(refinement_model_config("gemini")) == ["api_type", "model"]
    assert refinement_model_config("openai") == _LUNA
    assert "temperature" not in refinement_model_config("openai")
    assert studio_model_spec("gemini")["label"] == "Gemini 3.8 Flash"
    assert studio_model_spec("openai")["label"] == "GPT-6 Luna"
    validate_studio_model_settings()
    with pytest.raises(ValueError, match="Unknown refinement model"):
        refinement_model_config("anthropic")  # type: ignore[arg-type]


def test_model_and_label_overrides(monkeypatch):
    # An explicit supported OpenAI model keeps its configured protocol.
    _openai(monkeypatch, model="gpt-5-mini")
    assert refinement_model_config("openai") == {"api_type": "openai", "model": "gpt-5-mini"}
    assert studio_model_spec("openai")["label"] == "gpt-5-mini"
    # An unknown model has no default options and shows its id until the operator names it.
    monkeypatch.setenv("MOZAIKS_STUDIO_GEMINI_MODEL", "gemini-4.0-pro")
    assert studio_model_spec("gemini")["label"] == "gemini-4.0-pro"
    monkeypatch.setenv("MOZAIKS_STUDIO_GEMINI_LABEL", "  Gemini 4 Pro  ")
    assert studio_model_spec("gemini") == {
        "api_type": "google", "model": "gemini-4.0-pro", "label": "Gemini 4 Pro", "options": {},
    }


@pytest.mark.parametrize(
    ("model", "responses", "effort", "options"),
    [
        (None, "false", None, {"use_responses_api": False, "reasoning_effort": "medium"}),
        (None, None, "high", {"use_responses_api": True, "reasoning": {"effort": "high"}}),
        (None, "1", "MAX", {"use_responses_api": True, "reasoning": {"effort": "max"}}),
        (None, None, "none", {"use_responses_api": True, "reasoning": {"effort": "none"}}),
        ("gpt-5-mini", None, "low", {"reasoning_effort": "low"}),
        ("gpt-5-mini", "TRUE", None, {"use_responses_api": True}),
    ],
)
def test_openai_request_options_use_stored_provider_keys(monkeypatch, model, responses, effort, options):
    _openai(monkeypatch, model=model, responses=responses, effort=effort)
    expected_model = model or "gpt-6-luna"
    assert refinement_model_config("openai") == {"api_type": "openai", "model": expected_model, **options}


def test_openai_options_do_not_apply_to_gemini(monkeypatch):
    _openai(monkeypatch, responses="true", effort="high")
    monkeypatch.setenv("MOZAIKS_STUDIO_GEMINI_REASONING_EFFORT", "high")
    assert refinement_model_config("gemini") == {"api_type": "google", "model": "gemini-3.8-flash"}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MOZAIKS_STUDIO_OPENAI_MODEL", "gpt 6 luna"),
        ("MOZAIKS_STUDIO_OPENAI_MODEL", "-gpt-6-luna"),
        ("MOZAIKS_STUDIO_OPENAI_MODEL", "models/../gpt"),
        ("MOZAIKS_STUDIO_GEMINI_MODEL", "g" * 129),
        ("MOZAIKS_STUDIO_OPENAI_USE_RESPONSES_API", "yes"),
        ("MOZAIKS_STUDIO_OPENAI_REASONING_EFFORT", "minimal"),
    ],
)
def test_invalid_settings_fail_closed_without_echoing_the_value(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    model_id = "gemini" if "GEMINI" in name else "openai"
    with pytest.raises(StudioModelConfigError) as error:
        refinement_model_config(model_id)
    assert name in str(error.value)
    assert value not in str(error.value)
    with pytest.raises(StudioModelConfigError):
        validate_studio_model_settings()


def test_blank_settings_keep_defaults(monkeypatch):
    monkeypatch.setenv("MOZAIKS_STUDIO_OPENAI_MODEL", "   ")
    monkeypatch.setenv("MOZAIKS_STUDIO_OPENAI_REASONING_EFFORT", "")
    assert refinement_model_config("openai") == _LUNA


@pytest.mark.asyncio
async def test_startup_refuses_an_invalid_setting(monkeypatch, tmp_path):
    from mozaiksai.core.startup.validation import StartupConfigError, run_startup_checks

    policy = tmp_path / "secrets.yaml"
    policy.write_text("version: 1\nprovider: {type: env}\nsecrets: []\n")
    monkeypatch.setenv("MOZAIKS_SECRETS_CONFIG_PATH", str(policy))
    monkeypatch.setenv("MOZAIKS_STARTUP_CHECKS", "warn")
    monkeypatch.setenv("MOZAIKS_STUDIO_OPENAI_MODEL", "not a model")
    with pytest.raises(StartupConfigError, match="MOZAIKS_STUDIO_OPENAI_MODEL"):
        await run_startup_checks()


@pytest.mark.asyncio
async def test_studio_lists_configured_labels(monkeypatch):
    from mozaiksai.hosts import studio_model_policy as policy
    from tests.test_studio_model_policy import _principal

    monkeypatch.setattr(policy, "_load_policy", AsyncMock(return_value=(policy.StudioModelPolicy(), False)))
    monkeypatch.setattr(policy, "_configured_models", lambda: {"gemini", "openai"})
    assert (await policy.studio_model_options(_principal()))["models"] == [
        {"id": "gemini", "label": "Gemini 3.8 Flash"}, {"id": "openai", "label": "GPT-6 Luna"},
    ]
    monkeypatch.setenv("MOZAIKS_STUDIO_OPENAI_LABEL", "Luna (reasoning)")
    assert (await policy.studio_model_options(_principal(), admin=True))["models"][1] == {
        "id": "openai", "label": "Luna (reasoning)", "configured": True,
    }
    assert policy.studio_model_label("openai") == "Luna (reasoning)"


def test_provider_key_check_follows_the_fixed_provider(monkeypatch):
    from mozaiksai.hosts import studio_model_policy as policy

    _openai(monkeypatch, model="gpt-5-mini")
    monkeypatch.setattr(policy, "resolve_configured_provider_key", lambda provider: "key" if provider == "openai" else "")
    assert policy._configured_models() == {"openai"}


def _binding(model: str) -> dict:
    return RunBuildBinding.model_validate({
        "build_registry_id": "appreg_tracker", "target_app_id": "tracker",
        "build_id": "build_1", "phase": "refinement", "refinement_model": model,
    }).model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("responses", "effort", "config_type", "field", "expected"),
    [
        (None, None, "OpenAIResponsesConfig", "reasoning", {"effort": "medium"}),
        ("false", "high", "OpenAICompletionsConfig", "reasoning_effort", "high"),
    ],
)
async def test_factory_build_agents_receive_studio_options(
    monkeypatch, responses, effort, config_type, field, expected,
):
    """The bound build model reaches the AG2 client config, not only the provider entry."""
    from mozaiksai.core.adapters import llm_fallback
    from mozaiksai.core.workflow import llm_config
    from mozaiksai.core.workflow.agents import factory
    from mozaiksai.core.workflow.outputs import structured
    from tests.test_structured_output_fail_closed import _FakeAgent, _patch_agent_factory

    real_get_llm_config = llm_config.get_llm_config
    _patch_agent_factory(
        monkeypatch, agent_config={"name": "PlainAgent", "structured_outputs_required": False}, registry={},
    )

    async def build(*_args, extra_config=None, **_kwargs):
        return await real_get_llm_config(extra_config=extra_config, cache=False)

    monkeypatch.setattr(llm_config, "get_llm_config", build)
    monkeypatch.setattr(structured, "get_llm_for_workflow", build)
    monkeypatch.setattr(factory, "llm_config_to_ag2_config", llm_fallback.llm_config_to_ag2_config)
    monkeypatch.setattr(llm_fallback, "resolve_configured_provider_key", lambda *_args, **_kwargs: "test-key")
    _openai(monkeypatch, responses=responses, effort=effort)

    await factory.create_agents("FactoryWorkflow", context_variables={"run_build_binding": _binding("openai")})

    assert len(_FakeAgent.created) == 1
    config = _FakeAgent.created[0].kwargs["config"]
    assert type(config).__name__ == config_type
    assert (config.model, config.api_key, getattr(config, field)) == ("gpt-6-luna", "test-key", expected)
    # A reasoning model receives no temperature value. The default Responses
    # config omits the field; Chat Completions has always passed None.
    if config_type == "OpenAIResponsesConfig":
        assert isinstance(config.temperature, Omit)
    else:
        assert config.temperature is None


@pytest.mark.asyncio
async def test_resumed_run_model_resolves_current_settings(monkeypatch):
    from mozaiksai.core.workflow import llm_config

    monkeypatch.setattr(llm_config, "resolve_configured_provider_key", lambda provider: f"{provider}-key")
    assert await llm_config.resolve_workflow_model("openai") == {**_LUNA, "api_key": "openai-key"}
    _openai(monkeypatch, model="gpt-5-mini")
    assert await llm_config.resolve_workflow_model("openai") == {
        "api_type": "openai", "model": "gpt-5-mini", "api_key": "openai-key",
    }


def test_refinement_override_reaches_the_structured_agent_config(monkeypatch):
    from mozaiksai.control_plane.config import ControlPlaneConfig
    from mozaiksai.core.adapters import ag2_agent_runner

    policy = ControlPlaneConfig.model_validate({
        "enabled": True,
        "llm_profiles": {"classifier": {"llm_config": {
            "api_type": "google", "model": "gemini-3.8-flash", "temperature": 0.2,
        }}},
        "classifier": {"enabled": True, "llm_profile": "classifier"},
    })
    llm = policy.for_refinement_model("openai").resolve_capability_llm_config("classifier")
    assert llm == _LUNA

    created = []
    monkeypatch.setattr(ag2_agent_runner, "resolve_configured_provider_key", lambda _provider: "test-key")
    monkeypatch.setattr(
        ag2_agent_runner, "Agent", lambda *args, config, **_kwargs: created.append(config) or SimpleNamespace(config=config),
    )
    ag2_agent_runner.AG2StructuredAgentRunner()._make_agent(
        agent_name="ChangeClassifier", system_prompt="Classify.", llm_config=llm, middleware=[],
    )
    (config,) = created
    assert type(config).__name__ == "OpenAIResponsesConfig"
    assert (config.model, config.api_key, config.reasoning) == ("gpt-6-luna", "test-key", {"effort": "medium"})
    # The profile's temperature does not reach the reasoning model.
    assert isinstance(config.temperature, Omit)


def test_module_reads_settings_at_call_time(monkeypatch):
    assert studio_models.studio_model_spec("openai")["model"] == "gpt-6-luna"
    monkeypatch.setenv("MOZAIKS_STUDIO_OPENAI_MODEL", "gpt-5-mini")
    assert studio_models.studio_model_spec("openai")["model"] == "gpt-5-mini"


@pytest.mark.parametrize("model_name", ["gpt-6-luna", "gpt-6-luna-2026-11-15"])
def test_gpt_6_luna_usage_estimate_uses_published_rates(monkeypatch, model_name):
    from mozaiksai.core.usage.pricing import estimate_token_cost

    for name in (
        "MOZAIKS_USAGE_PRICING_OVERRIDE_PATH", "MOZAIKS_USAGE_PRICING_CATALOG_PATH",
        "MOZAIKS_USAGE_PRICING_DISABLE_DEFAULT_CATALOG", "MOZAIKS_USAGE_INPUT_PER_1K_USD",
        "MOZAIKS_USAGE_OUTPUT_PER_1K_USD", "MOZAIKS_USAGE_CACHED_INPUT_PER_1K_USD",
        "MOZAIKS_USAGE_CACHED_PROMPT_PER_1K_USD",
    ):
        monkeypatch.delenv(name, raising=False)
    estimate = estimate_token_cost(
        model_name=model_name, prompt_tokens=2000, cached_prompt_tokens=1000, completion_tokens=1000,
    )
    # Per 1K tokens: input 0.0001, cached input 0.00001, output 0.0005.
    assert estimate.cost_source == "default_table"
    assert estimate.estimated_cost_usd == pytest.approx(0.0001 + 0.00001 + 0.0005)


def test_explicit_nano_setting_fails_closed_with_migration_message(monkeypatch):
    from mozaiksai.core.session.studio_models import StudioModelConfigError

    _openai(monkeypatch, model="gpt-5-nano")
    with pytest.raises(StudioModelConfigError, match="MOZAIKS_STUDIO_OPENAI_MODEL: GPT-5 Nano has been retired"):
        refinement_model_config("openai")
