"""
generate_and_download - Bundle generated app code and present AppWorkbench + DownloadCenter UI.

This tool:
1) Projects the current admitted app files and repair overlays
2) Adds authorized deterministic deployment and runtime scaffolding
3) Writes files under generated/apps/<app_id>/<build_id>/app/
4) Creates a ZIP bundle
5) Presents AppWorkbench export actions and (optionally) triggers export_to_github
"""


import asyncio
import json
import os
import re
import uuid
import zipfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

from pydantic import Field

from factory_app.app.modules.app_registry.backend.service import AppRegistryService
from factory_app.workflows._shared.pack_selection import record_reviewed_pack_rows
from factory_app.workflows._shared.platform.build_target import require_build_binding, stock_export
from factory_app.workflows._shared.platform.current_build import resolve_current_build_artifact
from factory_app.workflows.AppGenerator.tools.app_validation import run_app_bundle_acceptance_gate
from factory_app.workflows.AppGenerator.tools.code_file_utils import (
    admitted_app_file_map,
    compose_bundle_auth_routes,
    load_revision_baseline,
)
from factory_app.workflows.AppGenerator.tools.deployment_contract import (
    PRODUCTION_DEPLOYMENT_PROFILES,
    generate_deployment_artifacts,
    merge_dockerignore,
)
from factory_app.workflows.AppGenerator.tools.export_app_code import (
    export_app_code_to_github,
    resolve_export_gate,
)
from factory_app.workflows.AppGenerator.tools.hydrate_app_revision_context import (
    revision_source_artifact_id,
)
from factory_app.workflows.AppGenerator.tools.requirements_scanner import render_requirements
from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
    pin_workspace_pack_selections,
)
from factory_app.workflows.AppGenerator.tools.schema_migration import inject_migration_into_bundle
from factory_app.workflows.AppGenerator.tools.studio_validation import (
    verified_bundle_assets,
    verify_export_snapshot,
)
from logs.logging_config import get_workflow_logger
from mozaiksai.core.app_context.store import register_greenfield_app_context_version
from mozaiksai.core.artifacts.content_store import ContentNotFoundError
from mozaiksai.core.runtime.app.provenance import (
    AppProvenanceLoadError,
    AppProvenanceRuntime,
    build_default_app_provenance,
    dump_app_provenance_yaml,
    set_app_provenance_runtime,
)
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.agent_endpoints import (
    resolve_agent_api_url,
    resolve_agent_websocket_url,
)
from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
    configured_app_runtime_image_id,
)
from mozaiksai.core.workflow.generator_support.workflow_exports import get_latest_workflow_export
from mozaiksai.core.workflow.ui_tools import UIToolError, use_ui_tool
from mozaiksai.source_revision import (
    RuntimeRevisionRefused,
    current_runtime_revision,
    require_validator_runtime,
    runtime_requirement,
)

try:
    from logs.tools_logs import get_tool_logger as _get_tool_logger  # type: ignore
    from logs.tools_logs import log_tool_event as _log_tool_event
except Exception:  # pragma: no cover
    _get_tool_logger = None  # type: ignore
    _log_tool_event = None  # type: ignore

BuilderArtifactStore = None



def add_deployment_files(files_map: dict[str, str], deployment_files: dict[str, Any]) -> None:
    """Add the rendered deployment files, keeping an app's own .dockerignore rules.

    An existing .dockerignore is merged rather than replaced: the app's exclusions
    stay, and the required .env rules end the file so they still win.
    """
    rendered = {key: str(value) for key, value in deployment_files.items()}
    existing_ignore = files_map.get(".dockerignore")
    if ".dockerignore" in rendered and isinstance(existing_ignore, str) and existing_ignore.strip():
        rendered[".dockerignore"] = merge_dockerignore(existing_ignore)
    files_map.update(rendered)


async def apply_runtime_pin(files_map: dict[str, str], *, context_variables: Any) -> dict[str, Any]:
    """Pin the exact Mozaiks commit this process runs into the bundle, or record why not.

    The commit must also be the one the configured app test image records,
    because the final acceptance gate checks the app only inside that image.
    Pinned: requirements.txt starts with the archive line of that commit and
    provenance.yaml records ``runtime`` (created when absent); the record names
    the app test image whose label matched. Refused: no runtime line is
    written, requirements.txt starts with a comment naming the refusal, and any
    carried ``runtime`` is removed, so a repair or revision never re-exports a
    baseline's pin. The build itself continues either way; only export reads
    the returned record. Runs before the final acceptance gate, so acceptance
    covers the pinned bytes.
    """
    image_id = configured_app_runtime_image_id()
    try:
        revision = await asyncio.to_thread(current_runtime_revision)
        await asyncio.to_thread(require_validator_runtime, revision.commit, image_id)
    except RuntimeRevisionRefused as refusal:
        files_map["requirements.txt"] = render_requirements(files_map, runtime_requirement=None, unpinned=refusal)
        _set_bundle_runtime(files_map, None, context_variables=context_variables)
        return refusal.record()
    files_map["requirements.txt"] = render_requirements(
        files_map, runtime_requirement=runtime_requirement(revision.commit),
    )
    _set_bundle_runtime(
        files_map, AppProvenanceRuntime(revision=revision.commit, source="pinned"),
        context_variables=context_variables,
    )
    return {"status": "pinned", "revision": revision.commit, **({"validator_image_id": image_id} if image_id else {})}


def runtime_revision_notice(runtime_revision: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the App Workbench shows for a build whose runtime was not pinned, else ``None``."""
    if runtime_revision.get("status") != "refused":
        return None
    refusal = RuntimeRevisionRefused.from_record(runtime_revision)
    return {"status": "refused", "code": refusal.code, "message": refusal.message}


def _set_bundle_runtime(
    files_map: dict[str, str], runtime: AppProvenanceRuntime | None, *, context_variables: Any,
) -> None:
    text = files_map.get("provenance.yaml")
    if not isinstance(text, str):
        if runtime is None:
            return
        text = dump_app_provenance_yaml(build_default_app_provenance(
            app_kind="generated",
            created_mode="factory",
            workflow=str(_context_get(context_variables, "workflow_name") or "AppGenerator"),
            build_id=require_build_binding(context_variables).build_id,
            timestamp=_context_get(context_variables, "build_timestamp"),
        ))
    try:
        files_map["provenance.yaml"] = set_app_provenance_runtime(text, runtime)
    except AppProvenanceLoadError:
        # Acceptance reports invalid provenance; this step never rewrites it.
        files_map["provenance.yaml"] = text


async def _check_workbench_selection(
    context_variables: Any, *, app_id: str, user_id: str | None,
    artifact_version_id: str | None, response: dict[str, Any],
) -> dict[str, Any] | None:
    """Re-admit the saved selection after the user can have refined it."""
    try:
        if not user_id:
            raise ValueError("workbench_owner_missing")
        _, _, artifact = await resolve_current_build_artifact(
            context_variables, app_id=app_id, user_id=user_id, error_prefix="workbench",
        )
        selected = response.get("artifact_version_id")
        if selected is None and isinstance(response.get("data"), dict):
            selected = response["data"].get("artifact_version_id")
        if artifact.id != artifact_version_id or (selected is not None and selected != artifact.id):
            raise ValueError("workbench_artifact_not_current")
        if response.get("status") == "superseded":
            # A browser cannot manufacture the server's lifecycle disposition.
            raise ValueError("workbench_supersession_unverified")
        return None
    except ValueError as exc:
        superseded = str(exc) == "workbench_build_superseded"
        outcome = "superseded" if superseded else "blocked"
        message = (
            "This generation was superseded by a refinement and cannot complete. Continue in the new app review."
            if superseded else "This saved version is no longer available for this workbench. Reopen the app review."
        )
        _context_set(context_variables, "download_status", outcome)
        _context_set(context_variables, "app_download_ready", False)
        _context_set(context_variables, "download_result", None)
        _context_set(context_variables, "generated_app_dir", None)
        _context_set(context_variables, "generated_app_zip", None)
        if superseded:
            _context_set(context_variables, "app_build_failure_message", message)
        return {"status": outcome, "outcome": outcome, "error": str(exc), "message": message, "ui_files": []}


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in [here] + list(here.parents):
        if (parent / "mozaiksai").is_dir():
            return parent
    return here.parents[-1]


def _resolve_generated_artifacts_root() -> Path:
    raw = os.getenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", "generated").strip()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = _repo_root() / candidate
    return candidate.resolve()


def _safe_path_segment(value: Any, *, fallback: str) -> str:
    text = str(value or "").strip() or fallback
    text = re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip(".-")
    return text or fallback


def _resolve_app_output_dir(*, app_id: Any, build_id: Any) -> Path:
    return (
        _resolve_generated_artifacts_root()
        / "apps"
        / _safe_path_segment(app_id, fallback="local-app")
        / _safe_path_segment(build_id, fallback="local-build")
        / "app"
    )


def write_bundle_files(app_dir: Path, files: dict[str, str], binary_assets: dict[str, bytes]) -> list[str]:
    written: list[str] = []
    for rel_path, content in files.items():
        safe = _safe_relpath(rel_path)
        if not safe:
            continue
        out_path = app_dir / safe
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(str(content), encoding="utf-8", newline="")
        written.append(safe)
    for rel_path, data in binary_assets.items():
        out_path = app_dir / rel_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
        written.append(rel_path)
    return written


def archive_bundle(app_dir: Path, bundle_name: str, written_paths: list[str]) -> Path:
    zip_path = app_dir.parent / f"{bundle_name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        for rel_path in written_paths:
            file_path = app_dir / rel_path
            if file_path.exists() and file_path.is_file():
                zipf.write(file_path, arcname=f"{bundle_name}/{rel_path}")
    return zip_path


def _builder_artifact_store():
    global BuilderArtifactStore
    if BuilderArtifactStore is None:
        from mozaiksai.core.data.persistence.artifact_store import (
            BuilderArtifactStore as _BuilderArtifactStore,
        )

        BuilderArtifactStore = _BuilderArtifactStore
    return BuilderArtifactStore()


def _safe_relpath(raw: str) -> str | None:
    if not isinstance(raw, str):
        return None
    path = raw.replace("\\", "/").strip()
    if not path or path.startswith("/"):
        return None
    p = PurePosixPath(path)
    if p.is_absolute():
        return None
    if any(part in {".."} for part in p.parts):
        return None
    return str(p)


def _context_get(context_variables: Any | None, key: str) -> Any | None:
    if context_variables is None:
        return None
    if hasattr(context_variables, "get"):
        try:
            return detach(context_variables.get(key))
        except Exception:
            pass
    data = getattr(context_variables, "data", None)
    if isinstance(data, dict):
        return detach(data.get(key))
    if isinstance(context_variables, dict):
        return detach(context_variables.get(key))
    return None


def _pack_id(pack: dict[str, Any]) -> str:
    return str(pack.get("id") or pack.get("pack_id") or pack.get("capability_pack_id") or "").strip()


def _selected_capability_packs(context_variables: Any | None) -> list[dict[str, Any]]:
    from factory_app.workflows._shared.pack_selection import selected_pack_rows

    return selected_pack_rows(context_variables)


def _deployment_env_names(value: Any) -> list[str]:
    names: list[str] = []
    if not isinstance(value, list):
        return names
    for item in value:
        raw_name: Any
        if isinstance(item, str):
            raw_name = item
        elif isinstance(item, dict):
            raw_name = item.get("name") or item.get("variable") or item.get("env")
        else:
            continue
        name = str(raw_name or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def _deployment_env_for_capability_packs(capability_packs: list[dict[str, Any]]) -> dict[str, list[str]]:
    required: list[str] = []
    optional: list[str] = []
    secret: list[str] = []
    public: list[str] = []

    def add_required(name: str) -> None:
        if name not in required:
            required.append(name)

    def add_optional(name: str) -> None:
        if name not in optional:
            optional.append(name)

    def add_secret(name: str) -> None:
        if name not in secret:
            secret.append(name)

    def add_public(name: str) -> None:
        if name not in public:
            public.append(name)

    for pack in capability_packs:
        deployment_env = pack.get("deployment_env")
        if not isinstance(deployment_env, dict):
            continue
        for name in _deployment_env_names(deployment_env.get("required")):
            add_required(name)
        for name in _deployment_env_names(deployment_env.get("optional")):
            add_optional(name)
        for name in _deployment_env_names(deployment_env.get("secret")):
            add_secret(name)
            if name not in required:
                add_optional(name)
        for name in _deployment_env_names(deployment_env.get("public")):
            add_public(name)

    return {"required": required, "optional": optional, "secret": secret, "public": public}


def _context_set(context_variables: Any | None, key: str, value: Any) -> None:
    if context_variables is None or not hasattr(context_variables, "set"):
        return
    context_variables.set(key, value)


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "passed", "ready"}
    return bool(value)


def _generated_app_auth_required(files_map: dict[str, str]) -> bool:
    """Return whether the generated app manifest requires authentication."""
    for manifest_path in ("app.json", "app/app.json"):
        raw = files_map.get(manifest_path)
        if not raw:
            continue
        try:
            parsed = json.loads(str(raw))
        except Exception:
            continue
        if not isinstance(parsed, dict):
            continue
        if isinstance(parsed.get("authRequired"), bool):
            return bool(parsed["authRequired"])
    return False


def _format_bytes(num: int) -> str:
    try:
        value: float = float(num)
        for unit in ["bytes", "KB", "MB", "GB", "TB"]:
            if value < 1024 or unit == "TB":
                if unit == "bytes":
                    return f"{int(value)} bytes"
                return f"{value:.1f} {unit}"
            value /= 1024.0
    except Exception:
        return f"{num} bytes"
    return f"{num} bytes"


def _content_type_for_path(path: str) -> str:
    suffix = Path(path).suffix.lower()
    return {
        ".css": "text/css",
        ".html": "text/html",
        ".js": "text/javascript",
        ".json": "application/json",
        ".jsx": "text/javascript",
        ".md": "text/markdown",
        ".py": "text/x-python",
        ".ts": "text/typescript",
        ".tsx": "text/typescript",
        ".txt": "text/plain",
        ".yaml": "application/yaml",
        ".yml": "application/yaml",
    }.get(suffix, "application/octet-stream")


def _build_generated_files_manifest(
    *,
    bundle_name: str,
    app_dir: Path,
    written_paths: list[str],
) -> list[dict[str, Any]]:
    import hashlib

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_path in sorted(written_paths):
        safe = _safe_relpath(raw_path)
        if not safe or safe in seen:
            continue
        seen.add(safe)
        file_path = app_dir / safe
        if not file_path.exists() or not file_path.is_file():
            continue
        raw = file_path.read_bytes()
        manifest_path = safe.replace("\\", "/")
        entries.append(
            {
                "path": f"{bundle_name}/{manifest_path}",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "size_bytes": len(raw),
                "content_type": _content_type_for_path(safe),
            }
        )
    return entries


def _ensure_env_line(lines: list[str], key: str, value: str) -> list[str]:
    normalized_key = key.strip()
    if not normalized_key:
        return lines
    rendered = f"{normalized_key}={value or ''}"

    out: list[str] = []
    replaced = False
    for line in lines:
        if not isinstance(line, str):
            continue
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            out.append(line)
            continue
        k = stripped.split("=", 1)[0].strip()
        if k == normalized_key:
            out.append(rendered)
            replaced = True
        else:
            out.append(line)

    if not replaced:
        if out and out[-1].strip() != "":
            out.append("")
        out.append(rendered)
    return out


async def _inject_agent_context_env(*, files_map: dict[str, str], app_id: str, context_variables: Any | None) -> None:
    """Best-effort: ensure bundle contains agent endpoint env placeholders."""

    agent_ws = None
    agent_api = None

    if context_variables is not None and hasattr(context_variables, "get"):
        try:
            agent_ws = context_variables.get("agent_websocket_url")
            agent_api = context_variables.get("agent_api_url")
        except Exception:
            agent_ws = None
            agent_api = None

    if not agent_ws or not agent_api:
        try:
            rec = await get_latest_workflow_export(app_id=app_id, workflow_type="agent-generator")
        except Exception:
            rec = None
        if isinstance(rec, dict):
            agent_ws = agent_ws or rec.get("agent_websocket_url")
            agent_api = agent_api or rec.get("agent_api_url")

    agent_ws = agent_ws or resolve_agent_websocket_url(app_id)
    agent_api = agent_api or resolve_agent_api_url(app_id)

    raw_env = files_map.get(".env.example") or ""
    lines = raw_env.splitlines()
    needs_guidance = not agent_ws or not agent_api
    guidance_marker = "# MozaiksAI: Agent endpoint configuration"
    if needs_guidance and guidance_marker not in raw_env:
        lines = [
            guidance_marker,
            "# VITE_AGENT_WEBSOCKET_URL / VITE_AGENT_API_URL are blank because this runtime could not resolve agent endpoints.",
            "# Fix: set MOZAIKS_AGENT_WEBSOCKET_URL_TEMPLATE and MOZAIKS_AGENT_API_URL_TEMPLATE in MozaiksAI `.env`,",
            "# or run AgentGenerator export to record endpoints into WorkflowExports, then regenerate this bundle.",
            "",
            *lines,
        ]
    lines = _ensure_env_line(lines, "VITE_APP_ID", str(app_id))
    lines = _ensure_env_line(lines, "VITE_AGENT_WEBSOCKET_URL", str(agent_ws or ""))
    lines = _ensure_env_line(lines, "VITE_AGENT_API_URL", str(agent_api or ""))
    files_map[".env.example"] = "\n".join(lines).rstrip() + "\n"


def _export_repair_outcome(acceptance: dict[str, Any]) -> str:
    bundle = acceptance.get("bundle_repair") or {}
    if acceptance.get("task_recovery_request"):
        return "repair_tasks"
    if bundle.get("status") == "needs_revision":
        return {
            "AppSchemaAgent": "repair_schema",
            "DatabaseAgent": "repair_database",
            "ConfigMiddlewareAgent": "repair_integration",
            "ServiceAgent": "repair_service",
            "ModelAgent": "repair_models",
            "ControllerAgent": "repair_controller",
            "RefinementHarnessAgent": "repair_harness",
            "FrontendStubAgent": "repair_frontend",
        }.get(str(bundle.get("target_agent") or ""), "blocked")
    return "blocked"


async def _emit_deployment_event(*, chat_id: str | None, status: str, data: dict) -> None:
    if not chat_id:
        return
    try:
        from mozaiksai.core.transport.simple_transport import SimpleTransport

        transport = await SimpleTransport.get_instance()
        await transport.send_event_to_ui(
            {
                "schema_version": "mozaiks.ui.event.v1",
                "type": f"chat.deployment_{status}",
                "data": {"timestamp": datetime.now(UTC).isoformat(), **data},
            },
            chat_id,
        )
    except Exception:
        return


async def _persist_pending_schema_migration(
    *,
    pending_migration: dict[str, Any] | None,
    app_id: str,
    build_id: str,
    workflow_name: str,
    chat_id: str | None,
    context_variables: Any | None,
    generated_app_dir: str,
) -> dict[str, Any] | None:
    if not isinstance(pending_migration, dict):
        return None
    migration_id = str(pending_migration.get("migration_id") or "").strip()
    if not migration_id:
        return None

    # The accepted snapshot already owns the migration file's exact bytes.
    # Registration records its history without materializing it a second time.
    artifact_version_id = None
    change_class = None
    if context_variables is not None and hasattr(context_variables, "get"):
        try:
            artifact_version_id = context_variables.get("artifact_version_id")
            change_class = context_variables.get("revision_scope")
        except Exception:
            artifact_version_id = None
            change_class = None

    store = _builder_artifact_store()
    record = await store.save_database_migration(
        app_id=str(app_id),
        build_id=str(build_id),
        artifact_version_id=str(artifact_version_id) if artifact_version_id else None,
        change_class=str(change_class) if change_class else None,
        migration=pending_migration,
        status="staged",
        source_workflow=workflow_name,
        source_chat_id=str(chat_id) if chat_id else None,
        generated_app_dir=generated_app_dir,
    )
    if context_variables is not None and hasattr(context_variables, "set"):
        try:
            context_variables.set("persisted_database_migration", record)
            context_variables.set(
                "staged_database_migration_path",
                f"data/migrations/{migration_id}.json",
            )
        except Exception:
            pass
    return record  # type: ignore[no-any-return]


async def _register_greenfield_app_context_for_bundle(
    *,
    app_bundle_artifact: Any,
    artifact_store: Any,
    files_manifest: list[dict[str, Any]],
    workflow_name: str,
    chat_id: str | None,
    context_variables: Any | None,
    raise_on_contract_error: bool = False,
) -> Any | None:
    try:
        from factory_app.workflows._shared.context_graph.export_context import (
            app_bundle_context_sources,
        )

        source_index, additional_refs = await app_bundle_context_sources(app_bundle_artifact, artifact_store)
        registered = await register_greenfield_app_context_version(
            app_bundle_artifact=app_bundle_artifact,
            artifact_store=artifact_store,
            files_manifest=files_manifest,
            source_workflow=workflow_name,
            source_chat_id=chat_id,
            make_current=True,
            **({"source_index": source_index, "additional_artifact_refs": additional_refs} if source_index is not None else {}),
        )
    except (TypeError, ValueError) as exc:
        if raise_on_contract_error or getattr(app_bundle_artifact, "canonical_inputs_version", {}).get("workflow_bundle"):
            raise
        wf_logger = get_workflow_logger(
            workflow_name=workflow_name,
            chat_id=chat_id,
            app_id=getattr(app_bundle_artifact, "app_id", None),
        )
        wf_logger.warning("Greenfield app-context registration skipped: %s", exc)
        _context_set(context_variables, "app_context_registration_warning", str(exc))
        return None
    except Exception as exc:
        wf_logger = get_workflow_logger(
            workflow_name=workflow_name,
            chat_id=chat_id,
            app_id=getattr(app_bundle_artifact, "app_id", None),
        )
        wf_logger.warning("Greenfield app-context registration failed: %s", exc)
        _context_set(context_variables, "app_context_registration_warning", str(exc))
        return None

    _context_set(context_variables, "app_context_version_id", registered.context_version.context_version_id)
    _context_set(context_variables, "app_context_artifact_version_id", registered.artifact_version.id)
    _context_set(context_variables, "greenfield_app_context_registered", True)
    return registered


async def _register_app_bundle_artifact_version(
    *,
    app_id: str,
    user_id: str | None,
    workflow_name: str,
    chat_id: str | None,
    bundle_name: str,
    zip_path: Path,
    app_dir: Path | None = None,
    written_paths: list[str] | None = None,
    context_variables: Any | None,
    artifact_store: Any | None = None,
    include_current_theme: bool = True,
    runtime_revision: Mapping[str, Any] | None = None,
):
    try:
        import hashlib

        from mozaiksai.core.artifacts import (
            ArtifactLifecycleStatus,
            ArtifactValidationStatus,
            get_artifact_store,
        )
        from mozaiksai.core.artifacts.content_store import get_artifact_content_store
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(f"Artifact store dependencies unavailable: {exc}") from exc

    parent_version_id = None
    validation_status_raw = None
    app_validation_status = None
    app_validation_strategy = None
    sandbox_session_id = None
    sandbox_provider = None
    if context_variables is not None and hasattr(context_variables, "get"):
        try:
            parent_version_id = revision_source_artifact_id(context_variables)
            validation_status_raw = context_variables.get("app_bundle_acceptance_status")
            # Sandbox build-validation outcome, persisted first-class so
            # "which builds passed e2b/docker validation" is queryable
            # instead of buried in the commit_metadata blob.
            app_validation_status = context_variables.get("app_validation_status")
            app_validation_strategy = context_variables.get("app_validation_strategy_used")
            validation_result = _context_get(context_variables, "app_validation_result")
            if isinstance(validation_result, dict):
                sandbox_session_id = validation_result.get("sandbox_session_id")
                sandbox_provider = validation_result.get("sandbox_provider")
        except ValueError:
            # An invalid declared parent must not turn a revision into a parentless draft.
            raise
        except Exception:
            parent_version_id = None
            validation_status_raw = None

    # Every build this saves, the first (parentless) one included, is a draft
    # for review. Generation is not acceptance: the build becomes current only
    # through an authorized acceptance (Studio's accept, or the staged
    # refinement acceptance), which writes the acceptance evidence.
    lifecycle_status = ArtifactLifecycleStatus.DRAFT

    normalized_status = str(validation_status_raw or "").strip().lower()
    validation_status = ArtifactValidationStatus.PENDING
    if normalized_status == "passed":
        validation_status = ArtifactValidationStatus.PASSED
    elif normalized_status == "failed":
        validation_status = ArtifactValidationStatus.FAILED

    raw = zip_path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    generated_files_manifest = (
        _build_generated_files_manifest(
            bundle_name=bundle_name,
            app_dir=app_dir,
            written_paths=written_paths or [],
        )
        if app_dir is not None and written_paths
        else []
    )
    # The archive identity comes from the one shared canonical formula: the
    # manifest records the bundle archive at exactly
    # {bundle_name}/{bundle_name}.zip, and a zip whose on-disk name disagrees
    # with the canonical archive name fails the build closed instead of
    # persisting a manifest that cannot be resolved.
    from mozaiksai.core.artifacts.models import canonical_bundle_archive_path

    canonical_archive_path = canonical_bundle_archive_path(bundle_name)
    if zip_path.name != f"{bundle_name}.zip":
        raise RuntimeError(
            f"bundle archive {zip_path.name!r} does not match the canonical "
            f"archive name {bundle_name}.zip"
        )
    files_manifest = [
        {
            "path": canonical_archive_path,
            "sha256": sha,
            "size_bytes": zip_path.stat().st_size,
            "content_type": "application/zip",
        },
        *generated_files_manifest,
    ]

    # Persist to content store if a non-local backend is configured.  The local
    # backend is skipped because artifact_path already covers that path.
    acceptance_result = _context_get(context_variables, "app_bundle_acceptance_result")
    selected_packs = _selected_capability_packs(context_variables)
    bundle_content_metadata: dict[str, Any] = {
        "artifact_path": str(zip_path.resolve()),
        "bundle_name": bundle_name,
        # Pin the accepted bytes before removing local catalog paths.
        "capability_packs": record_reviewed_pack_rows(
            pin_workspace_pack_selections(
                selected_packs,
                acceptance_result.get("resolved_capability_packs") if isinstance(acceptance_result, dict) else None,
                context_variables=context_variables,
            ),
            selected_packs,
        ),
    }
    if app_dir is not None:
        bundle_content_metadata["workspace_dir"] = str(app_dir.resolve())
    if runtime_revision is not None:
        # Export reads this record: a pinned revision, or the named reason it was refused.
        bundle_content_metadata["runtime_revision"] = dict(runtime_revision)
    binding = require_build_binding(context_variables)
    bundle_content_metadata.update(binding.model_dump())
    # Include the carry-forward preservation report in artifact metadata when present.
    cf_report = None
    if context_variables is not None and hasattr(context_variables, "get"):
        try:
            cf_report = _context_get(context_variables, "carry_forward_report")
        except Exception:
            pass
    if isinstance(cf_report, dict):
        bundle_content_metadata["carry_forward_report"] = cf_report
    validation_evidence = _context_get(context_variables, "app_bundle_validation_evidence")
    if isinstance(acceptance_result, dict):
        bundle_content_metadata["app_bundle_acceptance"] = acceptance_result
    if isinstance(validation_evidence, dict):
        bundle_content_metadata["validation_evidence"] = validation_evidence
    app_validation_result = _context_get(context_variables, "app_validation_result")
    if isinstance(app_validation_result, dict):
        bundle_content_metadata["app_validation_result"] = app_validation_result
    integration_test_result = _context_get(context_variables, "integration_test_result")
    if isinstance(integration_test_result, dict):
        bundle_content_metadata["integration_test_result"] = integration_test_result
    if generated_files_manifest:
        bundle_content_metadata["accepted_file_manifest"] = generated_files_manifest
    content_store = get_artifact_content_store()
    if content_store.backend_name != "local":
        try:
            # artifact_version_id is assigned after persistence; use a deterministic pending key.
            content_ref = await content_store.put_bundle(
                raw,
                app_id=str(app_id),
                artifact_version_id=f"pending_{sha[:16]}",
            )
            bundle_content_metadata["content_ref"] = content_ref
            bundle_content_metadata["content_backend"] = content_store.backend_name
        except Exception as cs_exc:
            wf_logger = get_workflow_logger(workflow_name=workflow_name, app_id=app_id)
            wf_logger.warning("Content store put_bundle failed; falling back to local path: %s", cs_exc)

    artifact_store = artifact_store or get_artifact_store()
    from factory_app.workflows._shared.export_inputs import export_input_versions

    canonical_inputs_version = await export_input_versions(
        context_variables, workflow=workflow_name, app_id=str(app_id), user_id=user_id,
        artifact_store=artifact_store, additional_families=("theme_capture",) if include_current_theme else (),
    )
    # A different workflow bundle may become current between acceptance and registration.
    workflow_check = (acceptance_result or {}).get("workflow_integration") or {}
    workflow_metadata = workflow_check.get("metadata") or {}
    workflow_source_id = workflow_metadata.get("source_artifact_version_id")
    if workflow_check.get("passed") is True and isinstance(workflow_source_id, str) and workflow_source_id:
        canonical_inputs_version["workflow_bundle"] = workflow_source_id
    if validation_status == ArtifactValidationStatus.PASSED:
        from mozaiksai.core.validation.compilation_inputs import capture_app_compilation_inputs

        compilation_inputs = await capture_app_compilation_inputs(
            context_variables, owner_user_id=str(user_id or ""), archive_sha256=sha, artifact_store=artifact_store,
        )
        if compilation_inputs is not None:
            bundle_content_metadata["compilation_inputs"] = compilation_inputs
            inputs = compilation_inputs["inputs"]
            for family in ("design_docs", "subscription_contract"):
                if _context_get(context_variables, f"{family}_artifact_version_id") and (
                    not inputs.get(family) or inputs[family]["record_id"] != canonical_inputs_version[family]
                ):
                    raise ValueError(f"Compilation differs from the pinned {family} export input")
                canonical_inputs_version.pop(family, None)
                if inputs.get(family) is not None:
                    canonical_inputs_version[family] = inputs[family]["record_id"]
        if (include_current_theme and workflow_name == "AppGenerator"
                and stock_export(context_variables)
                and {"design_docs", "subscription_contract"} <= canonical_inputs_version.keys()):
            from factory_app.workflows._shared.rebuild_provenance import capture_rebuild_inputs

            canonical_inputs_version, bundle_content_metadata["rebuild_inputs"] = await capture_rebuild_inputs(
                context_variables, binding=binding, owner=str(user_id or ""), source_chat_id=str(chat_id or ""),
                archive_sha256=sha, refs=canonical_inputs_version, load=artifact_store.get_build_record,
            )
    artifact_version = await artifact_store.create_build_record(
        app_id=str(app_id),
        build_family="app_bundle",
        build_key="app_bundle",
        parent_build_record_id=str(parent_version_id) if parent_version_id else None,
        canonical_inputs_version=canonical_inputs_version,
        files_manifest=files_manifest,
        source_workflow=workflow_name,
        source_chat_id=chat_id,
        lifecycle_status=lifecycle_status,
        validation_status=validation_status,
        app_validation_status=str(app_validation_status) if app_validation_status else None,
        app_validation_strategy=str(app_validation_strategy) if app_validation_strategy else None,
        sandbox_session_id=str(sandbox_session_id) if sandbox_session_id else None,
        sandbox_provider=str(sandbox_provider) if sandbox_provider else None,
        commit_metadata={
            "message": f"{workflow_name}: {bundle_name}",
            "author_user_id": user_id,
            "source_workflow": workflow_name,
            "source_chat_id": chat_id,
            "metadata": bundle_content_metadata,
        },
    )
    # The persisted record must identify exactly one canonical bundle archive
    # entry (unique application/zip entry under the persisted bundle_name
    # path) — the only manifest digest that may ever serve as bundle-digest
    # authority. A manifest that fails this resolves to no verifiable bundle,
    # so the build fails closed here instead of persisting an ambiguous record.
    from mozaiksai.core.artifacts.models import resolve_canonical_bundle_entry

    canonical_bundle_entry = resolve_canonical_bundle_entry(artifact_version)
    if canonical_bundle_entry.sha256 != sha:
        raise RuntimeError(
            "canonical bundle entry digest does not match the archive just "
            f"written for record {artifact_version.id!r}"
        )

    if context_variables is not None and hasattr(context_variables, "set"):
        try:
            context_variables.set("artifact_version_id", artifact_version.id)
        except Exception:
            pass
    await _register_greenfield_app_context_for_bundle(
        app_bundle_artifact=artifact_version,
        artifact_store=artifact_store,
        files_manifest=files_manifest,
        workflow_name=workflow_name,
        chat_id=chat_id,
        context_variables=context_variables,
    )
    return artifact_version


async def generate_and_download(
    DownloadRequest: Annotated[
        dict[str, Any],
        Field(description="Download configuration with confirmation_only and storage_backend options."),
    ],
    agent_message: Annotated[
        str,
        Field(description="Concise message, up to 140 chars, shown to the user in the download UI."),
    ],
    context_variables: Annotated[
        Any | None,
        Field(description="AG2-injected workflow context variables."),
    ] = None,
) -> dict[str, Any]:
    confirmation_only = bool((DownloadRequest or {}).get("confirmation_only", False))
    storage_backend = (DownloadRequest or {}).get("storage_backend", "none")
    description = (DownloadRequest or {}).get("description")
    include_dockerfiles = _is_truthy((DownloadRequest or {}).get("include_dockerfiles"))
    include_workflow = _is_truthy((DownloadRequest or {}).get("include_workflow"))
    include_compose = _is_truthy((DownloadRequest or {}).get("include_compose"))
    deployment_profile = str((DownloadRequest or {}).get("deployment_profile") or "").strip() or None

    chat_id: str | None = None
    app_id: str | None = None
    user_id: str | None = None
    binding = require_build_binding(context_variables)
    target_app_id = binding.target_app_id
    build_registry_id = binding.build_registry_id
    build_id = binding.build_id
    workflow_name = "AppGenerator"
    if context_variables is not None and hasattr(context_variables, "get"):
        try:
            chat_id = context_variables.get("chat_id")
            app_id = context_variables.get("app_id")
            user_id = context_variables.get("user_id")
            workflow_name = context_variables.get("workflow_name") or workflow_name
        except Exception:
            pass

    wf_logger = get_workflow_logger(workflow_name=workflow_name, chat_id=chat_id, app_id=app_id)
    tlog = None
    if _get_tool_logger:  # type: ignore[truthy-function]
        try:
            tlog = _get_tool_logger(tool_name="GenerateAndDownloadApp", chat_id=chat_id, app_id=app_id, workflow_name=workflow_name)
        except Exception:
            tlog = None

    agent_message_text = agent_message or description or "Your app bundle is ready to download."
    agent_message_id = f"msg_{uuid.uuid4().hex[:10]}"

    if not chat_id or not app_id:
        return {"status": "error", "message": "chat_id and app_id are required"}

    # Compose admitted repair copies as validation does, from the verified revision source.
    files_map = admitted_app_file_map(context_variables, revision_baseline=await load_revision_baseline(context_variables))
    if not files_map:
        return {"status": "error", "message": "No admitted app files are available to bundle."}

    # Merge Phase 7A carry-forward preserved declarative files.
    # These were written to context["carry_forward_additions"] by the resolver.
    # Generated output (files_map) wins — only fill paths not already present.
    carry_forward_additions = _context_get(context_variables, "carry_forward_additions")
    if isinstance(carry_forward_additions, dict) and carry_forward_additions:
        for cf_path, cf_content in carry_forward_additions.items():
            safe_cf = _safe_relpath(cf_path)
            if safe_cf and safe_cf not in files_map:
                files_map[safe_cf] = str(cf_content)

    if "app.json" in files_map:
        app_manifest = json.loads(files_map["app.json"])
        app_manifest["appId"] = target_app_id
        files_map["app.json"] = json.dumps(app_manifest, indent=2) + "\n"
    await _inject_agent_context_env(files_map=files_map, app_id=target_app_id, context_variables=context_variables)

    # The exact runtime pin is written before the final acceptance gate so the
    # contained load, smoke and snapshot digest cover the bytes that ship.
    runtime_revision = await apply_runtime_pin(files_map, context_variables=context_variables)
    if runtime_revision["status"] == "pinned":
        wf_logger.info("Pinned the app runtime to Mozaiks commit %s", runtime_revision["revision"])
    else:
        wf_logger.warning(
            "App runtime not pinned (%s: %s); the build continues and export is refused",
            runtime_revision["code"], runtime_revision["detail"],
        )

    # Inject any pending migration file produced by DatabaseAgent during refinement.
    pending_migration: dict[str, Any] | None = None
    if context_variables is not None and hasattr(context_variables, "get"):
        try:
            pending_migration = _context_get(context_variables, "pending_schema_migration")
        except Exception:
            pending_migration = None
    if isinstance(pending_migration, dict) and pending_migration.get("migration_id"):
        inject_migration_into_bundle(files_map, pending_migration, context_variables=context_variables)

    selected_capability_packs = _selected_capability_packs(context_variables)
    deployment_env = _deployment_env_for_capability_packs(selected_capability_packs)

    # Optional deterministic deployment scaffold outputs.
    # These remain provider-neutral and contain non-secret example env values only.
    if context_variables is not None and hasattr(context_variables, "get"):
        try:
            include_dockerfiles = include_dockerfiles or _is_truthy(context_variables.get("includeDockerfiles"))
            include_workflow = include_workflow or _is_truthy(context_variables.get("includeWorkflow"))
            include_compose = include_compose or _is_truthy(context_variables.get("includeCompose"))
            deployment_profile = deployment_profile or context_variables.get("deployment_profile")
        except Exception:
            pass
    deployment_profile = str(deployment_profile or "generic_container")
    production_deployment_profile = deployment_profile.strip().lower() in PRODUCTION_DEPLOYMENT_PROFILES
    if production_deployment_profile:
        include_dockerfiles = True
    if include_dockerfiles or include_workflow or include_compose or production_deployment_profile:
        deployment_contract = generate_deployment_artifacts(
            app_id=target_app_id,
            deployment_profile=deployment_profile,
            include_dockerfiles=include_dockerfiles,
            include_workflow=include_workflow,
            include_compose=include_compose,
            auth_required=_generated_app_auth_required(files_map),
            extra_required_variables=deployment_env["required"],
            extra_optional_variables=deployment_env["optional"],
            extra_secret_variables=deployment_env["secret"],
            extra_public_variables=deployment_env["public"],
        )
        deployment_files = deployment_contract.get("artifacts") if isinstance(deployment_contract, dict) else {}
        if isinstance(deployment_files, dict):
            add_deployment_files(files_map, deployment_files)
        if context_variables is not None and hasattr(context_variables, "set"):
            try:
                context_variables.set("deploy_target_spec", deployment_contract.get("deploy_target_spec"))
                context_variables.set("deployment_template_manifest", deployment_contract.get("deployment_manifest"))
                context_variables.set("deployment_contract_validation_errors", deployment_contract.get("bundle_errors") or [])
            except Exception:
                pass
        await _inject_agent_context_env(files_map=files_map, app_id=target_app_id, context_variables=context_variables)

    # Auth scaffold and app-schema routes have independent owners; compose their
    # normal declarations before final validation, without runtime route fallbacks.
    compose_bundle_auth_routes(files_map)

    acceptance_result = await run_app_bundle_acceptance_gate(
        files=files_map,
        context_variables=context_variables,
        capability_packs=selected_capability_packs,
    )
    if not acceptance_result.get("passed"):
        for failed_test in acceptance_result.get("failed_tests") or []:
            wf_logger.error("App bundle acceptance failure: %s", failed_test)
        return {
            "status": "error",
            "outcome": _export_repair_outcome(acceptance_result),
            "message": (
                "Required app validation checks have not completed. "
                "Resolve the reported validation prerequisites and run validation again."
                if acceptance_result.get("status") == "pending"
                else "Generated app bundle failed deterministic acceptance. "
                "Fix the reported contract errors and regenerate."
            ),
            "app_bundle_acceptance_status": acceptance_result.get("status"),
            "app_bundle_acceptance_result": acceptance_result,
            "bundle_errors": acceptance_result.get("bundle_scan", {}).get("errors") or [],
        }

    await verify_export_snapshot(context_variables, files_map, acceptance_result)
    export_gate = resolve_export_gate(context_variables, files=files_map)
    if not export_gate["allow_export"]:
        return {
            "status": "error",
            "outcome": "blocked",
            "message": "This draft is not ready for export. " + " ".join(export_gate["reasons"]),
            "export_gate": export_gate,
        }

    try:
        binary_assets = await verified_bundle_assets(context_variables, files_map)
    except (OSError, ValueError, zipfile.BadZipFile, ContentNotFoundError) as exc:
        return {
            "status": "error", "outcome": "blocked",
            "message": f"App bundle assets are unavailable: {exc}",
        }

    bundle_name = str(_context_get(context_variables, "app_name") or "GeneratedApp")

    # Normalize bundle name to a safe folder name
    # Derivation from the display name, constrained to the closed shared
    # bundle-name grammar (ASCII letters/digits/hyphen/underscore) that
    # validate_canonical_bundle_name enforces at read time.
    bundle_name = (
        "".join(
            ch
            for ch in bundle_name
            if ch.isascii() and (ch.isalnum() or ch in {"-", "_"})
        ).strip()
        or "GeneratedApp"
    )

    app_dir = _resolve_app_output_dir(app_id=target_app_id, build_id=build_id)
    app_dir.mkdir(parents=True, exist_ok=True)

    if tlog and _log_tool_event:  # type: ignore[truthy-function]
        _log_tool_event(tlog, action="write_files", status="start", file_count=len(files_map) + len(binary_assets))

    written_paths = write_bundle_files(app_dir, files_map, binary_assets)

    migration_record = await _persist_pending_schema_migration(
        pending_migration=pending_migration,
        app_id=target_app_id,
        build_id=build_id,
        workflow_name=workflow_name,
        chat_id=chat_id,
        context_variables=context_variables,
        generated_app_dir=str(app_dir.resolve()),
    )

    resolved_bundle_path = str(app_dir.resolve())

    zip_path = archive_bundle(app_dir, bundle_name, written_paths)

    zip_size = zip_path.stat().st_size
    artifact_version = await _register_app_bundle_artifact_version(
        app_id=target_app_id,
        user_id=user_id,
        workflow_name=workflow_name,
        chat_id=chat_id,
        bundle_name=bundle_name,
        zip_path=zip_path,
        app_dir=app_dir,
        written_paths=written_paths,
        context_variables=context_variables,
        runtime_revision=runtime_revision,
    )

    artifact_version_id = artifact_version.id if artifact_version else None
    workflow_sequence = str(_context_get(context_variables, "workflow_sequence") or "build")
    current_build_run = {
        "build_id": build_id,
        "workflow_sequence": workflow_sequence,
        "status": "review",
        "active_chat_id": chat_id,
        "active_workflow_id": workflow_name,
        "artifact_version_id": artifact_version_id,
        "bundle_path": resolved_bundle_path,
    }
    registry_update = await AppRegistryService().update_build_status(
        owner_user_id=str(user_id),
        build_registry_id=build_registry_id,
        status="review",
        bundle_path=resolved_bundle_path,
        artifact_version_id=artifact_version_id,
        workflow_sequence=workflow_sequence,
        active_chat_id=chat_id,
        active_workflow_id=workflow_name,
        current_build_run=current_build_run,
        expected_build_id=build_id,
    )
    if not registry_update["success"]:
        raise ValueError("Registered build target is no longer available")
    # Publish the same staged location as the registry for the review handoff.
    _context_set(context_variables, "lifecycle_state", "review")
    _context_set(context_variables, "bundle_path", resolved_bundle_path)

    ui_files = [
        {
            "name": f"{bundle_name}.zip",
            "size": _format_bytes(zip_size),
            "size_bytes": zip_size,
            "path": str(zip_path.resolve()),
            "id": "file-zip-bundle",
            "type": "zip",
        }
    ]

    ui_payload = {
        "downloadType": "single",
        "files": [] if confirmation_only else ui_files,
        "agent_message": agent_message_text,
        "description": agent_message_text,
        "title": "App Workbench",
        "workflow_name": workflow_name,
        "agent_message_id": agent_message_id,
        "stage": "confirm" if confirmation_only else "files_ready",
        "artifact_kind": "app_bundle",
        "artifact_key": "app_bundle",
        "artifact_version_id": artifact_version_id,
        "app_id": app_id,
        "target_app_id": target_app_id,
        "build_registry_id": build_registry_id,
        "source_chat_id": chat_id,
        # Workbench context (best-effort): allow ChatUI to render file tree + editor + preview.
        "generated_files": files_map,
    }
    runtime_notice = runtime_revision_notice(runtime_revision)
    if runtime_notice is not None:
        # Said where the owner looks after a build, not first at download.
        ui_payload["runtime_revision"] = runtime_notice
        ui_payload["agent_message"] = ui_payload["description"] = (
            f"Your app was built, but it cannot be downloaded yet. {runtime_notice['message']}"
        )
    if include_dockerfiles or include_workflow or include_compose:
        ui_payload["deployment_profile"] = deployment_profile
        ui_payload["deployment_artifacts_included"] = True
        if context_variables is not None and hasattr(context_variables, "get"):
            try:
                ui_payload["deploy_target_spec"] = _context_get(context_variables, "deploy_target_spec")
                ui_payload["deployment_template_manifest"] = _context_get(context_variables, "deployment_template_manifest")
                ui_payload["deployment_contract_validation_errors"] = _context_get(context_variables, "deployment_contract_validation_errors")
            except Exception:
                pass
    if migration_record:
        ui_payload["database_migration"] = migration_record
    # Best-effort: include validation/integration context for the AppWorkbench.
    if context_variables is not None and hasattr(context_variables, "get"):
        try:
            ui_payload["app_validation_status"] = _context_get(context_variables, "app_validation_status")
            ui_payload["app_validation_strategy_used"] = _context_get(context_variables, "app_validation_strategy_used")
            ui_payload["app_validation_preview_url"] = _context_get(context_variables, "app_validation_preview_url")
            ui_payload["app_validation_result"] = _context_get(context_variables, "app_validation_result")
            ui_payload["integration_tests_passed"] = _context_get(context_variables, "integration_tests_passed")
            ui_payload["integration_test_result"] = _context_get(context_variables, "integration_test_result")
            ui_payload["app_bundle_acceptance_status"] = _context_get(context_variables, "app_bundle_acceptance_status")
            ui_payload["app_bundle_acceptance_result"] = _context_get(context_variables, "app_bundle_acceptance_result")
        except Exception:
            pass

    try:
        response = await use_ui_tool(
            tool_id="AppWorkbench",
            payload=ui_payload,
            chat_id=chat_id,
            workflow_name=workflow_name,
        )
    except UIToolError:
        raise
    except Exception as e:
        wf_logger.error("UI interaction failed: %s", e, exc_info=True)
        raise UIToolError("Failed during file download UI interaction") from e

    selection_failure = await _check_workbench_selection(
        context_variables, app_id=app_id, user_id=user_id,
        artifact_version_id=artifact_version_id, response=response,
    )
    if selection_failure:
        return selection_failure

    if response.get("status") == "cancelled":
        _context_set(context_variables, "download_status", "cancelled")
        _context_set(context_variables, "app_download_ready", False)
        return {
            "status": "cancelled",
            "outcome": "cancelled",
            "ui_response": response,
            "agent_message_id": agent_message_id,
            "ui_files": [],
            "message": "User declined download",
        }

    # Optional GitHub export (triggered by DownloadCenter action)
    deployment_result: dict[str, Any] | None = None
    try:
        action = None
        if isinstance(response, dict):
            action = response.get("action")
            if not action and isinstance(response.get("data"), dict):
                action = response["data"].get("action")

        if action == "export_to_github":
            gate = resolve_export_gate(context_variables)
            allow_export = bool(gate["allow_export"])
            reasons: list[str] = list(gate["reasons"])

            if not allow_export:
                error_msg = "Export blocked: " + " ".join(reasons) if reasons else "Export blocked."
                wf_logger.warning(error_msg)
                await _emit_deployment_event(
                    chat_id=chat_id,
                    status="failed",
                    data={
                        "app_id": app_id,
                        "error": error_msg,
                        "message": error_msg,
                        "blocked": True,
                        "reasons": reasons,
                    },
                )
                deployment_result = {
                    "success": False,
                    "error": error_msg,
                    "workflow_type": "app-generator",
                    "blocked": True,
                    "reasons": reasons,
                    "app_bundle_acceptance_status": gate["app_bundle_acceptance_status"],
                    "app_validation_status": gate["app_validation_status"],
                    "app_validation_strategy_used": gate["app_validation_strategy_used"],
                    "integration_tests_passed": gate["integration_tests_passed"],
                }
                action = None
                return {
                    "status": "blocked",
                    "outcome": "blocked",
                    "ui_response": response,
                    "agent_message_id": agent_message_id,
                    "ui_files": ui_files,
                    "bundle_dir": str(app_dir.resolve()),
                    "bundle_zip": str(zip_path.resolve()),
                    "deployment": deployment_result,
                    "file_count": len(written_paths),
                    "files_written": written_paths,
                    "storage_backend": storage_backend,
                }

            repo_name = None
            commit_message = "Initial code generation from Mozaiks AI"
            if isinstance(response, dict):
                repo_name = response.get("repo_name") or response.get("repoName")
                commit_message = response.get("commit_message") or response.get("commitMessage") or commit_message
                if isinstance(response.get("data"), dict):
                    repo_name = response["data"].get("repo_name") or response["data"].get("repoName") or repo_name
                    commit_message = (
                        response["data"].get("commit_message")
                        or response["data"].get("commitMessage")
                        or commit_message
                    )
            deployment_result = await export_app_code_to_github(
                bundle_path=str(zip_path.resolve()),
                app_id=target_app_id,
                repo_name=repo_name,
                commit_message=commit_message,
                user_id=user_id,
                context_variables=context_variables,
            )
    except Exception as deploy_err:
        wf_logger.warning("GitHub export flow failed: %s", deploy_err)
        deployment_result = {"success": False, "error": "GitHub export failed; inspect export status before retrying."}

    selection_failure = await _check_workbench_selection(
        context_variables, app_id=app_id, user_id=user_id,
        artifact_version_id=artifact_version_id, response=response,
    )
    if selection_failure:
        return selection_failure

    download_result = {
        "bundle_dir": str(app_dir.resolve()),
        "bundle_zip": str(zip_path.resolve()),
        "file_count": len(written_paths),
        "files_written": written_paths,
        "storage_backend": storage_backend,
    }
    _context_set(context_variables, "generated_app_dir", download_result["bundle_dir"])
    _context_set(context_variables, "generated_app_zip", download_result["bundle_zip"])
    _context_set(context_variables, "download_status", "ready")
    _context_set(context_variables, "app_download_ready", True)
    _context_set(context_variables, "download_result", download_result)

    export_failed = action == "export_to_github" and (
        not isinstance(deployment_result, dict) or deployment_result.get("success") is not True
    )
    return {
        "status": "error" if export_failed else "success",
        "outcome": "blocked" if export_failed else "ready",
        "ui_response": response,
        "agent_message_id": agent_message_id,
        "ui_files": ui_files,
        "bundle_dir": download_result["bundle_dir"],
        "bundle_zip": download_result["bundle_zip"],
        **({"deployment": deployment_result} if deployment_result is not None else {}),
        "file_count": download_result["file_count"],
        "files_written": download_result["files_written"],
        "storage_backend": storage_backend,
    }


