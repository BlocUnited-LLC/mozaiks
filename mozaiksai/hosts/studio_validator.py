"""Read-only admission for first builds in a CLI-launched Studio."""

from __future__ import annotations

import os
from asyncio import to_thread
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from mozaiksai import source_revision
from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
    configured_app_runtime_image_id,
)

if TYPE_CHECKING:
    from mozaiksai.core.workflow.pack.schema import GlobalPackGraph


async def check_fresh_build(
    record: dict[str, Any] | None, *, app_id: str, user_id: str, build_registry_id: str,
) -> None:
    if not record or (
        record.get("owner_user_id") != user_id or record.get("chat_app_id") != app_id
        or record.get("build_registry_id") != build_registry_id
    ):
        raise HTTPException(404, "Build context not found")
    if record.get("lifecycle_state") != "draft" or any(
        record.get(key) is not None for key in (
            "active_chat_id", "current_build_run", "artifact_version_id", "bundle_path", "genesis_import",
        )
    ):
        return
    try:
        image = configured_app_runtime_image_id()
        if image:
            revision = await to_thread(source_revision.current_runtime_revision)
            await to_thread(source_revision.require_validator_runtime, revision.commit, image)
            return
    except source_revision.RuntimeRevisionRefused:
        pass
    raise HTTPException(
        409, "A new build requires a local app test image matching Studio. Check Docker and "
        "MOZAIKS_APP_RUNTIME_IMAGE_ID, or restart from a clean Mozaiks source checkout with "
        "python -m mozaiks studio --dir <workspace> --open --build-validator.",
    )


def local_studio() -> bool:
    return os.environ.get("_MOZAIKS_CLI_STUDIO") == "1"


async def check_selector_build(pack: GlobalPackGraph, *, app_id: str, user_id: str, build_registry_id: str) -> None:
    """Match the registered route, without resolving or mutating a session."""
    from factory_app.app.modules.app_registry.backend.service import AppRegistryService
    from mozaiksai.core.workflow.pack.config import get_transition

    selector = get_transition(pack, "app_type_selector")
    if not selector or not any(
        option.id == "greenfield_app" and option.route_type == "workflow"
        and option.route_to == "ValueEngine" and option.sequence == "build"
        for option in selector.options or ()
    ):
        return
    record = (await AppRegistryService().get_app_record(
        owner_user_id=user_id, build_registry_id=build_registry_id,
    )).get("app")
    await check_fresh_build(record, app_id=app_id, user_id=user_id, build_registry_id=build_registry_id)
