from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

logger = logging.getLogger(__name__)

from mozaiksai.core.session.build_binding import RefinementModel, refinement_model_config
from mozaiksai.core.workflow.paths import resolve_active_app_root
from mozaiksai.resources import resolve_factory_app_root

ControlPlaneLLMProfileId = Literal[
    "classifier",
    "impact_analyzer",
    "architecture",
    "planner_replanner",
    "codegen",
    "surface_regeneration",
    "reviewer_validator",
]

ALLOWED_CONTROL_PLANE_LLM_PROFILE_IDS: tuple[str, ...] = (
    "classifier",
    "impact_analyzer",
    "architecture",
    "planner_replanner",
    "codegen",
    "surface_regeneration",
    "reviewer_validator",
)


class ControlPlaneLLMProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: str = ""
    expected_behavior: str = ""
    llm_config: dict[str, Any] | None = None


class ControlPlaneCapabilityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    llm_profile: ControlPlaneLLMProfileId | None = None


class ControlPlaneCodingProviderBudget(BaseModel):
    """Hard execution bounds for one coding provider.

    These are ceilings the runtime enforces outside the model — the provider
    cannot raise them, and exceeding one fails the attempt closed.
    """

    model_config = ConfigDict(extra="forbid")

    max_files: int = Field(default=3, ge=1, le=50)
    max_diff_bytes: int = Field(default=262_144, ge=1024, le=16_777_216)
    max_wall_seconds: int = Field(default=600, ge=30, le=3600)


class ControlPlaneACPProviderConfig(BaseModel):
    """Configuration for the ACP-backed CLI coding provider.

    Declarative surface only: provider ids, adapter selection, and budgets.
    Credentials, model env vars, and adapter connection details never live in
    refinement policy — they are supplied through the host environment and
    secret manager at spawn time.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    adapter: Literal["claude_code", "codex", "opencode"] = "claude_code"
    budget: ControlPlaneCodingProviderBudget = Field(default_factory=ControlPlaneCodingProviderBudget)


class ControlPlaneCodingProvidersConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    acp: ControlPlaneACPProviderConfig = Field(default_factory=ControlPlaneACPProviderConfig)


class ControlPlaneCodingCapabilityConfig(ControlPlaneCapabilityConfig):
    """Coding capability config: the shared capability gate plus provider policy."""

    providers: ControlPlaneCodingProvidersConfig = Field(default_factory=ControlPlaneCodingProvidersConfig)


class ControlPlaneContractSurfaceCapabilityConfig(ControlPlaneCapabilityConfig):
    """Separate models for contract-surface selection and file regeneration."""

    regeneration_llm_profile: ControlPlaneLLMProfileId | None = None


class ControlPlaneConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["mozaiks.refinement.policy.v1"] = "mozaiks.refinement.policy.v1"
    enabled: bool = False
    profile: str | None = None
    model_override: RefinementModel | None = None
    llm_profiles: dict[ControlPlaneLLMProfileId, ControlPlaneLLMProfileConfig] = Field(default_factory=dict)
    classifier: ControlPlaneCapabilityConfig = Field(default_factory=ControlPlaneCapabilityConfig)
    coding: ControlPlaneCodingCapabilityConfig = Field(default_factory=ControlPlaneCodingCapabilityConfig)
    contract_surface: ControlPlaneContractSurfaceCapabilityConfig = Field(
        default_factory=ControlPlaneContractSurfaceCapabilityConfig
    )
    scope: ControlPlaneCapabilityConfig = Field(default_factory=ControlPlaneCapabilityConfig)
    dependency_graph: ControlPlaneCapabilityConfig = Field(default_factory=ControlPlaneCapabilityConfig)

    @field_validator("llm_profiles", mode="before")
    @classmethod
    def _validate_llm_profile_ids(cls, value: Any) -> Any:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("refinement_policy.llm_profiles must be an object keyed by profile id")
        unknown = sorted(str(key) for key in value if str(key) not in ALLOWED_CONTROL_PLANE_LLM_PROFILE_IDS)
        if unknown:
            allowed = ", ".join(ALLOWED_CONTROL_PLANE_LLM_PROFILE_IDS)
            raise ValueError(f"Unknown refinement policy LLM profile id(s): {', '.join(unknown)}. Allowed: {allowed}.")
        return value

    @model_validator(mode="after")
    def _validate_enabled_checkpoint_profiles(self) -> ControlPlaneConfig:
        if self.enabled:
            for capability in ("classifier", "scope", "contract_surface", "coding", "dependency_graph"):
                if getattr(self, capability).enabled:
                    self.resolve_capability_llm_config(capability)
            if self.contract_surface.enabled:
                self.resolve_contract_surface_regeneration_llm_config()
        return self

    def for_refinement_model(self, model: RefinementModel | None) -> ControlPlaneConfig:
        return self if model is None else self.model_copy(update={"model_override": model})

    def classifier_enabled(self) -> bool:
        return bool(self.enabled and self.classifier.enabled)

    def coding_enabled(self) -> bool:
        return bool(self.enabled and self.coding.enabled)

    def _resolve_profile_llm_config(self, *, profile_id: ControlPlaneLLMProfileId | None, owner: str) -> dict[str, Any]:
        if profile_id is None:
            raise ValueError(f"{owner} requires llm_profile")
        profile = self.llm_profiles.get(profile_id)
        if profile is None:
            raise ValueError(f"{owner} references unknown LLM profile '{profile_id}'")
        llm_config = profile.llm_config
        if not isinstance(llm_config, dict):
            raise ValueError(f"{owner} LLM profile '{profile_id}' requires a non-empty model")
        if "config_list" in llm_config:
            raise ValueError(f"{owner} LLM profile '{profile_id}' must use a flat model configuration; config_list is not supported")
        model = llm_config.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"{owner} LLM profile '{profile_id}' requires a non-empty model")
        if self.model_override is not None:
            selected = refinement_model_config(self.model_override)
            use_responses = bool(selected.get("use_responses_api", selected.get("responses_api", False)))
            profile_responses = bool(llm_config.get("use_responses_api", llm_config.get("responses_api", False)))
            if llm_config.get("api_type") == "google":
                # The Studio selector uses bare IDs. Gemini also accepts models/<id>.
                model = model.removeprefix("models/")
            if (
                (llm_config.get("api_type"), model) == (selected["api_type"], selected["model"])
                and profile_responses == use_responses
            ):
                # Keep only the matching protocol's operator-owned transport
                # settings. The saved selector does not supply these values.
                protocol_options: tuple[str, ...]
                if selected["api_type"] == "google":
                    protocol_options = ("api_version", "max_output_tokens", "thinking_level")
                elif use_responses:
                    protocol_options = ("max_output_tokens", "store")
                else:
                    protocol_options = ("max_completion_tokens", "max_tokens")
                selected.update({
                    key: llm_config[key]
                    for key in (
                        "base_url", "max_retries", "retry_count", "schema_validation_retries",
                        *protocol_options,
                    )
                    if key in llm_config
                })
            return selected
        return dict(llm_config)

    def resolve_capability_llm_config(self, capability: str) -> dict[str, Any]:
        capability_config = getattr(self, capability, None)
        if not isinstance(capability_config, ControlPlaneCapabilityConfig):
            raise ValueError(f"Unknown refinement capability '{capability}'")
        return self._resolve_profile_llm_config(
            profile_id=capability_config.llm_profile,
            owner=f"Refinement capability '{capability}'",
        )

    def resolve_contract_surface_regeneration_llm_config(self) -> dict[str, Any]:
        """Resolve the declared generation model before any surface call starts."""
        return self._resolve_profile_llm_config(
            profile_id=self.contract_surface.regeneration_llm_profile,
            owner="contract_surface.regeneration_llm_profile",
        )


def resolve_refinement_policy_config_path(app_root: Path | None = None) -> Path:
    """Return the path to the workspace LLM profile config (``app/config/refinement_policy.yaml``).

    The canonical location is ``{workspace}/app/config/refinement_policy.yaml`` — co-located
    with ``ai.json`` in the operator-facing config directory.
    """
    if app_root is not None:
        return (app_root / "config" / "refinement_policy.yaml").resolve()

    active_root = resolve_active_app_root()
    active_path = (active_root / "config" / "refinement_policy.yaml").resolve()
    if active_path.exists():
        return active_path

    factory_root = resolve_factory_app_root()
    if factory_root is not None:
        factory_path = (factory_root / "app" / "config" / "refinement_policy.yaml").resolve()
        if factory_path.exists():
            return factory_path

    return active_path


def load_control_plane_config_yaml(app_root: Path | None = None) -> dict[str, Any]:
    config_path = resolve_refinement_policy_config_path(app_root)
    if not config_path.exists():
        return {}

    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("REFINEMENT_POLICY_LOAD_FAILED %s: %s", config_path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def load_control_plane_config(app_root: Path | None = None) -> ControlPlaneConfig:
    raw = load_control_plane_config_yaml(app_root)
    if not isinstance(raw, dict) or not raw:
        config_path = resolve_refinement_policy_config_path(app_root)
        if config_path.exists():
            # Config file exists but failed to parse — already logged at WARNING by
            # load_control_plane_config_yaml. Surface the disabled state here too.
            logger.warning(
                "REFINEMENT_POLICY_DISABLED: config at %s failed to parse; "
                "refinement engine running with all app-local features disabled",
                config_path,
            )
        return ControlPlaneConfig()
    cfg = ControlPlaneConfig.model_validate(raw)
    logger.info(
        "REFINEMENT_POLICY_LOADED: enabled=%s path=%s",
        cfg.enabled,
        resolve_refinement_policy_config_path(app_root),
    )
    return cfg


def load_refinement_policy_config(app_root: Path | None = None) -> ControlPlaneConfig:
    return load_control_plane_config(app_root)
