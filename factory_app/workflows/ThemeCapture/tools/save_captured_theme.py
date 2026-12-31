"""Persist the ThemeCapture artifact and emit a review card."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from factory_app.workflows._shared.platform.build_target import require_build_binding, stock_export
from factory_app.workflows._shared.theme_background import (
    ThemeBackgroundAsset,
    apply_theme_background,
    resolve_background_asset,
    store_theme_background,
)
from factory_app.workflows.ThemeCapture.tools.stage_app_theme import stage_app_theme
from mozaiksai.core.artifacts import persist_summary_artifact
from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore
from mozaiksai.core.media.raster import raster_available
from mozaiksai.core.media.store import get_media_asset_store
from mozaiksai.core.runtime.app.theme_contract import validate_page_title_theme
from mozaiksai.core.secrets import SecretResolutionError
from mozaiksai.core.workflow.agents.factory import active_workflow_tool_run
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.llm_config import resolve_workflow_model, workflow_model_catalog
from mozaiksai.core.workflow.ui_tools import emit_ui_surface, use_ui_tool

logger = logging.getLogger(__name__)


class BackgroundChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["keep", "solid", "logo", "upload", "generate", "generated", "back"]
    attachment_id: str | None = Field(default=None, max_length=120)
    prompt: str | None = Field(default=None, max_length=500)
    ui_event_id: str | None = None


def _set_context_value(context_variables: Any | None, key: str, value: Any) -> None:
    if context_variables is None or not key:
        return
    try:
        if hasattr(context_variables, "set"):
            context_variables.set(key, value)
            return
    except Exception:
        pass
    try:
        context_variables[key] = value
    except Exception:
        return


async def save_captured_theme(
    context_variables: Annotated[Any | None, "Runtime context"] = None,
) -> dict[str, Any]:
    """Persist the canonical captured theme_config and emit a preview card."""
    if not context_variables:
        return {"success": False, "error": "No context provided"}

    data = detach(context_variables.get("structured_output"))
    if not data:
        return {
            "success": False,
            "error": "No structured output from ThemeConfigAssemblerAgent",
        }

    agent_message = data.get("agent_message", "Theme captured successfully.")
    theme_config = {key: value for key, value in data.items() if key != "agent_message"}
    try:
        validate_page_title_theme(theme_config)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

    if context_variables.get("theme_background_picker_ready") is True:
        return await _choose_background(context_variables, theme_config, agent_message, "save_captured_theme")
    return await _save_theme(context_variables, theme_config, agent_message)


async def _can_generate(context: Any) -> bool:
    model = require_build_binding(context).refinement_model
    try:
        if model:
            provider = await resolve_workflow_model(model)
        else:
            default, catalog = await workflow_model_catalog()
            provider = catalog.get(default) if default else None
    except (SecretResolutionError, ValueError):
        return False
    if not provider:
        return False
    api_type = provider.get("api_type", "openai")
    return api_type == "openai" or (api_type == "google" and "image" in str(provider.get("model", "")).lower())


def _saved_assets(context: Any) -> dict[str, Any]:
    parent = detach(context.get("parent_theme_config"))
    assets = parent.get("assets") if isinstance(parent, dict) else None
    return assets if isinstance(assets, dict) else {}


def _read_choice(response: object) -> BackgroundChoice | None:
    if isinstance(response, dict) and response.get("status") == "cancelled":
        return None
    return BackgroundChoice.model_validate(response)


def _require_theme_run() -> tuple[str, str, str, str]:
    run = active_workflow_tool_run()
    if run[0] != "ThemeCapture":
        raise PermissionError("An active ThemeCapture session is required")
    return run


async def _choose_background(
    context: Any, theme: dict[str, Any], message: str, tool: str, *, error: str | None = None,
) -> dict[str, Any]:
    workflow, app_id, chat_id, user_id = run = _require_theme_run()
    saved = _saved_assets(context)
    raster = raster_available()
    logo = saved.get("logo")
    # The resolver verifies the actual asset against the bound revision.
    has_logo = bool(logo) and (raster or (isinstance(logo, str) and logo.lower().endswith(".svg")))
    can_generate = raster and await _can_generate(context)
    colors = theme.get("colors") or {}
    for _ in range(5):
        response = await use_ui_tool(
            tool,
            {
                "app_id": app_id, "user_id": user_id, "chat_id": chat_id,
                "background_color": (colors.get("background") or {}).get("base"),
                "can_keep": bool(saved.get("chatbackgroundImage")),
                "raster_available": raster,
                "has_logo": has_logo,
                "can_generate": can_generate,
                "error": error,
            },
            chat_id=chat_id, workflow_name=workflow,
        )
        choice = None
        try:
            choice = _read_choice(response)
            if choice is None:
                break
            if choice.mode in {"generated", "back"} or (choice.mode == "keep" and not saved.get("chatbackgroundImage")):
                raise ValueError("Choose an available background.")
            if not raster and (
                choice.mode in {"upload", "generate"}
                or (choice.mode == "logo" and (not has_logo or choice.attachment_id))
            ):
                error = "Image processing is unavailable. Choose another background."
                continue
            if choice.mode == "generate":
                if not can_generate:
                    raise ValueError("Image generation needs an image-capable model. Choose another background.")
                direction = (choice.prompt or "").strip() or "A subtle abstract texture that fits this app."
                palette = ", ".join(
                    color for slot, variant in colors.items()
                    if slot in {"primary", "secondary", "accent"} and isinstance(variant, dict)
                    and isinstance(color := variant.get("main"), str)
                )
                _set_context_value(context, "theme_background_pending", {
                    "theme": theme, "message": message, "requested_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
                })
                _set_context_value(context, "theme_background_prompt", f"{direction}\nTheme palette: {palette}")
                return {"success": True, "outcome": "generate"}
            asset = await resolve_background_asset(choice.model_dump(), context, run)
        except ValidationError:
            error = "Choose an available background."
            continue
        except ValueError as exc:
            if choice and choice.mode == "logo":
                has_logo = False
            error = str(exc)
            continue
        except OSError:
            error = "The selected image could not be read. Choose another image."
            continue
        return await _save_theme(context, theme, message, background_mode=choice.mode, background_asset=asset)
    return {"success": False, "outcome": "blocked", "error": "No chat background choice was saved."}


async def review_generated_background(
    context_variables: Annotated[Any | None, "Runtime context"] = None,
) -> dict[str, Any]:
    workflow, app_id, chat_id, user_id = run = _require_theme_run()
    pending = detach(context_variables.get("theme_background_pending")) if context_variables is not None else None
    if not isinstance(pending, dict) or not isinstance(pending.get("theme"), dict):
        return {"success": False, "outcome": "blocked", "error": "No generated background was requested."}
    theme, message = pending["theme"], pending["message"]
    tool = "review_generated_background"
    if not raster_available():
        return await _choose_background(
            context_variables, theme, message, tool,
            error="Image processing is unavailable. Choose another background.",
        )
    started = datetime.fromisoformat(pending["requested_at"])
    candidates = await get_media_asset_store().list_generated_assets_for_chat(app_id=app_id, chat_id=chat_id, limit=20)
    asset_id = next((
        asset.asset_id for asset in candidates
        if asset.source_workflow == workflow
        and asset.generation_params.get("agent_name") == "ThemeBackgroundImageAgent"
        and asset.created_at.replace(tzinfo=asset.created_at.tzinfo or UTC) >= started
        and asset.media_type.startswith("image/")
    ), None)
    if asset_id:
        try:
            asset = await resolve_background_asset({"mode": "generated", "asset_id": asset_id}, context_variables, run)
        except (ValueError, OSError):
            asset = None
        if asset is not None:
            response = await use_ui_tool(
                tool,
                {
                    "app_id": app_id, "user_id": user_id, "chat_id": chat_id,
                    "background_color": ((theme.get("colors") or {}).get("background") or {}).get("base"),
                    "raster_available": True,
                    "generated_image": {
                        "url": f"/api/media/assets/{quote(app_id, safe='')}/{quote(asset_id, safe='')}/content",
                    },
                },
                chat_id=chat_id, workflow_name=workflow,
            )
            try:
                choice = _read_choice(response)
            except ValidationError:
                choice = None
            if choice and choice.mode == "generated":
                return await _save_theme(context_variables, theme, message, background_mode="generated", background_asset=asset)
            if choice is None:
                return {"success": False, "outcome": "blocked", "error": "No chat background choice was saved."}
            return await _choose_background(context_variables, theme, message, tool)
    return await _choose_background(
        context_variables, theme, message, tool,
        error="The model did not return a usable image. Try again or choose another background.",
    )


async def _save_theme(
    context_variables: Any,
    theme_config: dict[str, Any],
    agent_message: str,
    *,
    background_mode: str = "keep",
    background_asset: ThemeBackgroundAsset | None = None,
) -> dict[str, Any]:
    binding = require_build_binding(context_variables)
    chat_id = context_variables.get("chat_id")
    app_id = binding.target_app_id
    app_url = context_variables.get("app_url")
    user_id = context_variables.get("user_id")
    build_mode = "revision" if binding.phase == "refinement" else "genesis"
    bounded_revision = context_variables.get("workflow_sequence") == "app_theme_revision"
    draft_id = None
    if bounded_revision:
        theme_config, draft_id = await stage_app_theme(
            context_variables, theme_config, background_mode=background_mode, background_asset=background_asset,
        )
    else:
        theme_config.setdefault("assets", {})["chatbackgroundImage"] = _saved_assets(context_variables).get("chatbackgroundImage")
        theme_config = apply_theme_background(theme_config, background_mode, background_asset)
    identity = theme_config.get("identity") or {}
    colors = theme_config.get("colors") or {}
    fonts = theme_config.get("fonts") or {}
    theme_v2 = theme_config.get("theme") or {}

    persistence_id = app_id
    now = datetime.now(UTC)

    if not bounded_revision:
        source_chat_id = str(chat_id) if chat_id else None
        if background_asset is not None and source_chat_id is None:
            raise ValueError("A theme background requires an active ThemeCapture chat")
        concept_id = context_variables.get("concept_artifact_version_id")
        if stock_export(context_variables) and not (concept_id and source_chat_id):
            raise ValueError("ThemeCapture requires the approved concept pin and source chat")
        if concept_id:
            from factory_app.workflows._shared.rebuild_provenance import approved_concept
            from mozaiksai.core.artifacts import get_artifact_store

            await approved_concept(get_artifact_store().get_build_record, binding, user_id, concept_id)
        store = BuilderArtifactStore()
        await store.save_theme_capture(
            app_id=persistence_id,
            chat_id=source_chat_id,
            app_url=app_url,
            identity=identity,
            theme_config=theme_config,
        )
        try:
            background = await store_theme_background(background_asset) if background_asset is not None else None
            summary = await persist_summary_artifact(
                app_id=persistence_id,
                artifact_kind="theme_capture",
                artifact_key="theme_capture",
                summary_payload={
                    "app_id": persistence_id,
                    "chat_id": source_chat_id,
                    "app_url": app_url,
                    "identity": identity,
                    "theme_config": theme_config,
                    "build_id": binding.build_id,
                    "build_registry_id": binding.build_registry_id,
                    **({"background_asset": background} if background else {}),
                    "updated_at": now.isoformat(),
                },
                source_workflow="ThemeCapture",
                source_chat_id=source_chat_id,
                author_user_id=str(user_id) if user_id else None,
                revision_mode=str(build_mode or "").strip().lower() == "revision",
                build_binding=binding if concept_id else None,
                canonical_inputs_version={"concept": concept_id} if concept_id else None,
                input_artifact_kinds=() if concept_id else ("concept",),
            )
        except Exception as exc:
            logger.warning("[ThemeCapture] Generic theme artifact persistence failed: %s", exc)
            raise
        if (background or concept_id) and source_chat_id is not None:
            await store.pin_theme_capture_asset(
                app_id=persistence_id, chat_id=source_chat_id, theme_config=theme_config, artifact_version_id=summary.id,
            )

    ui_payload = {
        "title": f"Theme: {identity.get('app_name', 'Captured Theme')}",
        "message": agent_message,
        "appearance": theme_v2.get("appearance", "system"),
        "primaryColor": colors.get("primary", {}).get("main", "#06b6d4"),
        "secondaryColor": colors.get("secondary", {}).get("main", "#8b5cf6"),
        "accentColor": colors.get("accent", {}).get("main", "#f59e0b"),
        "backgroundColor": colors.get("background", {}).get("base", "#0b1220"),
        "surfaceColor": colors.get("background", {}).get("surface", "#0f1724"),
        "bodyFont": fonts.get("body", {}).get("family", "system-ui"),
        "headingFont": fonts.get("heading", {}).get("family", "system-ui"),
        "variant": theme_v2.get("variant", "modern"),
        "radius": theme_v2.get("radius", "medium"),
        "themeConfig": theme_config,
    }

    await emit_ui_surface(
        "ThemePreviewCard",
        ui_payload,
        chat_id=str(chat_id) if chat_id else None,
        workflow_name="ThemeCapture",
        agent_name="ThemeConfigAssemblerAgent",
    )

    _set_context_value(context_variables, "captured_theme_config", theme_config)
    _set_context_value(context_variables, "theme_capture_persisted", True)
    _set_context_value(context_variables, "theme_background_pending", None)

    logger.info(
        "[ThemeCapture] Saved theme for '%s' (app_id=%s)",
        identity.get("app_name", "unknown"),
        persistence_id,
    )

    return {
        "success": True,
        "outcome": "saved",
        "message": agent_message,
        "app_id": persistence_id,
        "theme_config_keys": list(theme_config.keys()),
        **({"draft_build_record_id": draft_id} if draft_id else {}),
    }
