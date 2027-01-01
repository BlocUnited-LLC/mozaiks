"""Owner-bound, disposable canonical-app previews over SandboxPort."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import shlex
import time
import zipfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Any, Protocol, cast, runtime_checkable
from urllib.parse import urlsplit

import yaml

from logs.logging_config import get_core_logger
from mozaiksai.core.auth.adapters.base import AuthError
from mozaiksai.core.auth.adapters.keycloak import (
    ACCESS_TOKEN_TYPE_CLAIM,
    ACCESS_TOKEN_TYPE_VALUE,
    keycloak_issuer,
)
from mozaiksai.core.auth.adapters.registry import resolve_auth_config
from mozaiksai.core.ports.sandbox import SandboxPort, SandboxRunResult
from mozaiksai.core.runtime.app.auth_contract import validate_app_auth_contract
from mozaiksai.core.runtime.app.paths import APP_AUTH_CONFIG_PATH, app_bundle_workspace_path
from mozaiksai.core.sandbox import journey_preview
from mozaiksai.core.sandbox.keycloak_registration import (
    KeycloakPreviewRegistrationError,
    keycloak_preview_registration_configured,
    resolve_keycloak_preview_registrar,
)
from mozaiksai.core.sandbox.preview_runtime import NOT_READY_EXIT, REPORTED_START_ERROR_EXIT
from mozaiksai.core.sandbox.preview_store import (
    MongoPreviewStore,
    PreviewCapacityError,
    PreviewLeaseLostError,
    PreviewOperationBusy,
)
from mozaiksai.core.semantics.archive import read_archive_manifest
from mozaiksai.source_revision import (
    RUNTIME_DISTRIBUTION,
    is_runtime_requirement_line,
    runtime_requirement_extras,
)

logger = get_core_logger("artifact_preview_sessions")
_ARTIFACT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
_SANDBOX_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
_RUNTIME = "python -m mozaiksai.core.sandbox.preview_runtime"


def _reported_start_error(result: SandboxRunResult) -> str | None:
    """The preview runtime's own configuration error, as its ``check`` command reports it.

    Without this the manager waited out the whole readiness deadline after the
    runtime had already exited, and reported only that nothing became healthy.
    """
    if result.success or result.exit_code != REPORTED_START_ERROR_EXIT:
        return None
    return " ".join((result.stdout or "").split())[:300] or "the preview runtime reported a configuration error"


_PREVIEW_PORT = 3000
_ENV_PREFIX = "MOZAIKS_PREVIEW_ENV_"
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SEALED_ARCHIVE_MAX_BYTES = 80_000_000
_SEALED_TOTAL_FILE_MAX_BYTES = 64_000_000
_SEALED_ARCHIVE_MAX_FILES = 2_000
_SEALED_FILE_MAX_BYTES = 8_000_000
_KEYCLOAK_CLEANUP_GRACE_SECONDS = 120


@runtime_checkable
class _SealedCandidateStager(Protocol):
    async def stage_sealed_files(self, *, session_id: str, files: dict[str, bytes]) -> None: ...


@runtime_checkable
class _QualifiedPreviewAuth(Protocol):
    def qualified_preview_auth(self, session_id: str, settings: dict[str, str]) -> dict[str, str]: ...


def _sealed_archive_files(
    data: bytes, digest: str, target_app_id: str, *, require_auth: bool = False,
) -> dict[str, bytes]:
    """Bound and verify a canonical app archive before allocating a provider."""
    if not isinstance(data, bytes) or len(data) > _SEALED_ARCHIVE_MAX_BYTES:
        raise ValueError("Sealed preview archive exceeds its byte limit")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest) or digest != f"sha256:{hashlib.sha256(data).hexdigest()}":
        raise ValueError("Sealed preview archive digest does not match")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > _SEALED_ARCHIVE_MAX_FILES or sum(info.file_size for info in infos) > _SEALED_TOTAL_FILE_MAX_BYTES or any(
                info.file_size > _SEALED_FILE_MAX_BYTES or info.compress_type != zipfile.ZIP_STORED
                for info in infos
            ):
                raise ValueError("Sealed preview archive exceeds its file limits")
    except zipfile.BadZipFile as exc:
        raise ValueError("Sealed preview requires a canonical archive") from exc
    manifest = read_archive_manifest(data)
    paths = [entry.path for entry in manifest.entries]
    if "app/app.json" not in paths or any(
        path != "requirements.txt" and not path.startswith(("app/", "workflows/"))
        for path in paths
    ):
        raise ValueError("Sealed preview archive contains unsupported paths")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = {path: archive.read(path) for path in paths}

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate app manifest key")
        return result

    def reject_constant(_value: str) -> None:
        raise ValueError("Non-JSON app manifest constant")

    try:
        raw_manifest = files["app/app.json"].decode("utf-8")
        app_manifest = json.loads(
            raw_manifest, object_pairs_hook=unique_object, parse_constant=reject_constant,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Sealed preview requires a canonical app.json") from exc
    if not isinstance(app_manifest, dict) or app_manifest.get("appId") != target_app_id:
        raise ValueError("Sealed preview appId does not match the owned target")
    if require_auth:
        if app_manifest.get("authRequired") is not True:
            raise ValueError("Sealed validation identities require an authenticated app")
        try:
            validate_app_auth_contract(yaml.safe_load(files[app_bundle_workspace_path(APP_AUTH_CONFIG_PATH)]))
        except (KeyError, UnicodeError, ValueError, yaml.YAMLError):
            raise ValueError("Sealed validation identities require a valid authentication contract") from None
    return files


def is_valid_artifact_id(value: str) -> bool:
    return isinstance(value, str) and bool(_ARTIFACT_ID_RE.fullmatch(value))


def is_valid_sandbox_id(value: str) -> bool:
    return isinstance(value, str) and bool(_SANDBOX_ID_RE.fullmatch(value))


def _utcnow() -> datetime:
    return datetime.now(UTC)


def sandbox_workspace_root(provider: str) -> str:
    root = "/workspace" if provider == "docker" else (os.getenv("SANDBOX_WORKDIR") or "/home/user/app")
    path = PurePosixPath(root)
    if not path.is_absolute() or str(path) == "/" or ".." in path.parts or "\x00" in root:
        raise ValueError("SANDBOX_WORKDIR must be an absolute sandbox path")
    return str(path).rstrip("/")


def sandbox_resource_environment() -> dict[str, str]:
    return {
        "MOZAIKS_WEB_SHELL_PATH": "/opt/mozaiks/web_shell",
        "MOZAIKS_CHAT_UI_PATH": "/opt/mozaiks/chat-ui",
        "MOZAIKS_FACTORY_APP_PATH": "/opt/mozaiks/factory_app",
        "VITE_MOZAIKS_PREVIEW": "true",
    }


def preview_resource_environment() -> dict[str, str]:
    # Interactive previews explicitly opt in to forwarded environment values.
    env = {
        **sandbox_resource_environment(),
        **{name[len(_ENV_PREFIX):]: value for name, value in os.environ.items() if name.startswith(_ENV_PREFIX)},
        "VITE_MOZAIKS_PREVIEW": "true",
    }
    claim_setting = "AUTH_ACCESS_TOKEN_TYPE_CLAIM"
    value_setting = "AUTH_ACCESS_TOKEN_TYPE_VALUE"
    if claim_setting in env or value_setting in env:
        return env

    issuer = env.get("AUTH_ISSUER", "").strip()
    audience = env.get("AUTH_AUDIENCE", "").strip()
    client = env.get("VITE_OIDC_CLIENT_ID", "").strip()
    if not issuer or issuer != env.get("VITE_OIDC_AUTHORITY", "").rstrip("/"):
        return env
    if not audience or not client or audience == client:
        return env

    try:
        studio_auth = resolve_auth_config()
        preview_auth = resolve_auth_config(environ=env)
    except AuthError:
        # Let each host report its own misconfiguration through its normal validation.
        return env
    if studio_auth.provider != "keycloak" or preview_auth.provider != "jwt":
        return env
    server = studio_auth.settings.get("KEYCLOAK_URL", "")
    realm = studio_auth.settings.get("KEYCLOAK_REALM", "")
    studio_audience = studio_auth.settings.get("KEYCLOAK_CLIENT_ID", "").strip()
    # Keycloak signs the access-token marker in the payload. Bind this default
    # to the Studio realm while keeping the preview's own API audience.
    if (
        server
        and realm
        and studio_audience
        and issuer == keycloak_issuer(server, realm)
        and audience != studio_audience
    ):
        env[claim_setting] = ACCESS_TOKEN_TYPE_CLAIM
        env[value_setting] = ACCESS_TOKEN_TYPE_VALUE
    return env


def _safe_relpath(raw: str) -> str | None:
    value = str(raw or "").replace("\\", "/")
    path = PurePosixPath(value)
    if not value or value != value.strip() or value.startswith("/") or ":" in value or "\x00" in value:
        return None
    if ".." in path.parts or str(path) == ".":
        return None
    return str(path)


def resolve_preview_provider(
    env: dict[str, str] | None = None, *, provider: str | None = None,
) -> tuple[str, SandboxPort]:
    env_map = os.environ if env is None else env
    requested = str(provider if provider is not None else env_map.get("MOZAIKS_PREVIEW_PROVIDER", "")).strip().lower()
    if provider is None and requested == "e2b" and "MOZAIKS_JOURNEY_GATEWAY_BASE_URL" in env_map:
        raise ValueError("Journey qualification requires a local Docker preview")
    if requested == "e2b":
        if not str(env_map.get("E2B_API_KEY", "")).strip():
            raise RuntimeError(
                "E2B_API_KEY is required when MOZAIKS_PREVIEW_PROVIDER=e2b"
            )
        from mozaiksai.core.adapters.e2b_sandbox import get_e2b_sandbox

        return "e2b", get_e2b_sandbox()
    if requested not in ({"docker"} if provider is not None else {"", "docker"}):
        raise ValueError(
            f"Unsupported preview provider {requested!r}; expected 'docker' or 'e2b'"
        )
    from mozaiksai.core.adapters.docker_sandbox import docker_available, get_docker_sandbox

    if docker_available():
        return "docker", get_docker_sandbox()
    raise RuntimeError("No preview sandbox available. Start the configured local Docker sandbox provider.")


@dataclass
class PreviewSessionState:
    sandbox_id: str
    artifact_id: str
    app_id: str
    user_id: str
    target_app_id: str
    build_registry_id: str
    provider: str
    created_at: datetime
    expires_at: datetime
    sealed_archive_sha256: str | None = None
    sealed_image_id: str | None = None
    phase: str = "active"
    session_id: str | None = None
    status: str = "starting"
    preview_url: str | None = None
    last_error: str | None = None
    last_access_at: datetime = field(default_factory=_utcnow)
    manifest: str | None = None
    paths: list[str] = field(default_factory=list)
    has_requirements: bool = False
    health_checked_at: datetime | None = None
    keycloak_issuer: str | None = None
    keycloak_cleanup_grace: bool = False
    preview_mode: str | None = None
    journey_instance: str | None = None

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> PreviewSessionState:
        return cls(**{name: record[name] for name in cls.__dataclass_fields__ if name in record})

    def payload(self) -> dict[str, Any]:
        snapshot = asdict(self)
        return {name: snapshot[name] for name in (
            "session_id", "status", "preview_url", "last_error", "last_access_at",
            "manifest", "paths", "has_requirements", "health_checked_at", "keycloak_issuer", "keycloak_cleanup_grace",
        )}


def _preview_requirements(text: str) -> str:
    """The bundle's requirements.txt as the preview image installs it.

    The preview image is the Mozaiks runtime, and its install step constrains
    every package to the image's own ``pip list --format=freeze``. Installing
    the bundle's runtime pin (an archive URL) would download and rebuild that
    runtime inside every preview, so every runtime line is replaced by one
    bare distribution name carrying the extras those lines asked for, such as
    ``mozaiks[azure]``. pip then keeps the installed runtime ("Requirement
    already satisfied") and installs only the dependencies those extras
    declare in the image's own metadata. Runtime lines without extras are
    dropped; requirements without a runtime line are returned unchanged.
    """
    lines = text.splitlines()
    runtime = [line for line in lines if is_runtime_requirement_line(line)]
    if not runtime:
        return text
    extras = sorted({extra for line in runtime for extra in runtime_requirement_extras(line)})
    kept = [line for line in lines if not is_runtime_requirement_line(line)]
    if extras:
        kept.insert(0, f"{RUNTIME_DISTRIBUTION}[{','.join(extras)}]")
    return "\n".join(kept) + "\n" if kept else ""


class ArtifactPreviewSessionManager:
    """Studio preview lifecycle; Mongo owns identity, admission and operation leases."""

    def __init__(
        self, *, provider_resolver: Callable[[], tuple[str, SandboxPort]] | None = None,
        startup_timeout_seconds: float = 120, store: MongoPreviewStore | None = None,
    ) -> None:
        self._store = store if store is not None else MongoPreviewStore()
        self._ws_clients: dict[str, set[Any]] = {}
        self._ws_status: dict[str, dict[str, Any]] = {}
        self._provider_resolver = provider_resolver
        self._ttl_minutes = self._positive_setting("SANDBOX_TTL_MINUTES", 30)
        self._max_sessions = self._positive_setting("SANDBOX_MAX_SESSIONS", 20)
        self._max_owner_sessions = self._positive_setting("SANDBOX_MAX_OWNER_SESSIONS", 2)
        self._max_pending = self._positive_setting("SANDBOX_MAX_PENDING", 20)
        self._max_parallel_creates = self._positive_setting("SANDBOX_MAX_PARALLEL_CREATES", 4)
        self._queue_seconds = self._positive_setting("SANDBOX_QUEUE_TIMEOUT_SECONDS", 15)
        self._lease_seconds = self._positive_setting("SANDBOX_OPERATION_LEASE_SECONDS", 60)
        self._template = os.getenv("SANDBOX_TEMPLATE") or None
        self._startup_timeout_seconds = startup_timeout_seconds
        self._allocation_timeout_seconds = 60
        self._health_interval_seconds = 10
        self._poll_seconds = 0.1

    @staticmethod
    def _positive_setting(name: str, default: int) -> int:
        value = int(os.getenv(name) or str(default))
        if value <= 0:
            raise ValueError(f"{name} must be positive")
        return value

    def _workdir(self, provider: str) -> str:
        return sandbox_workspace_root(provider)

    def _adapter(self, provider: str) -> SandboxPort:
        if self._provider_resolver is None:
            # Selection controls new allocations; durable provider identity
            # controls every operation on a session that already exists.
            return resolve_preview_provider(provider=provider)[1]
        resolved_provider, adapter = self._provider_resolver()
        if resolved_provider != provider:
            raise RuntimeError("Preview adapter does not match the stored provider")
        return adapter

    def _selected_provider(self) -> tuple[str, SandboxPort]:
        return (self._provider_resolver or resolve_preview_provider)()

    @staticmethod
    def _is_expired(state: PreviewSessionState) -> bool:
        return _utcnow() >= state.expires_at

    @staticmethod
    def _message(state: PreviewSessionState) -> dict[str, Any]:
        return {
            "type": "status", "status": state.status,
            "previewUrl": state.preview_url, "lastError": state.last_error,
        }

    async def _broadcast(self, sandbox_id: str, message: dict[str, Any]) -> None:
        self._ws_status[sandbox_id] = message
        for websocket in list(self._ws_clients.get(sandbox_id, set())):
            try:
                await asyncio.wait_for(websocket.send_json(message), timeout=2)
            except Exception:
                self._ws_clients.get(sandbox_id, set()).discard(websocket)
        if not self._ws_clients.get(sandbox_id):
            self._ws_status.pop(sandbox_id, None)

    async def register_ws(self, sandbox_id: str, websocket: Any) -> None:
        state = await self._ensure_alive(sandbox_id)
        self._ws_clients.setdefault(sandbox_id, set()).add(websocket)
        message = self._message(state)
        self._ws_status[sandbox_id] = message
        await websocket.send_json(message)

    async def unregister_ws(self, sandbox_id: str, websocket: Any) -> None:
        self._ws_clients.get(sandbox_id, set()).discard(websocket)
        if not self._ws_clients.get(sandbox_id):
            self._ws_clients.pop(sandbox_id, None)
            self._ws_status.pop(sandbox_id, None)

    async def _close_websockets(self, sandbox_id: str) -> None:
        for websocket in list(self._ws_clients.pop(sandbox_id, set())):
            try:
                await asyncio.wait_for(websocket.close(), timeout=2)
            except Exception:
                pass
        self._ws_status.pop(sandbox_id, None)

    async def refresh_websockets(self) -> None:
        # Each worker observes durable status for only its locally connected clients.
        # No provider command is issued per client or per WebSocket poll.
        for sandbox_id in list(self._ws_clients):
            record = await self._store.get(sandbox_id)
            if record is None:
                await self._broadcast(sandbox_id, {
                    "type": "status", "status": "error", "previewUrl": None,
                    "lastError": "Preview stopped",
                })
                await self._close_websockets(sandbox_id)
                continue
            message = self._message(PreviewSessionState.from_record(record))
            if self._ws_status.get(sandbox_id) != message:
                await self._broadcast(sandbox_id, message)

    async def create_or_reuse(
        self, artifact_id: str, *, app_id: str, user_id: str, target_app_id: str, build_registry_id: str,
        document_only: bool = False,
    ) -> PreviewSessionState:
        if not all(is_valid_artifact_id(value) for value in (artifact_id, app_id, target_app_id, build_registry_id)) or not user_id:
            raise ValueError("Invalid preview identity")
        if document_only and journey_preview.enabled():
            raise ValueError("Journey qualification requires an interactive local Docker preview")
        provider, adapter = ("e2b", self._adapter("e2b")) if document_only else self._selected_provider()
        identity = dict(
            artifact_id=artifact_id, app_id=app_id, user_id=user_id,
            target_app_id=target_app_id, build_registry_id=build_registry_id, provider=provider,
        )
        if journey_preview.enabled():
            if provider != "docker":
                raise ValueError("Journey qualification requires Docker")
            identity["journey_instance"] = await journey_preview.gateway_instance()
        if document_only:
            identity["preview_mode"] = "document"
        return await self._create(identity, adapter)

    async def create_sealed_candidate(
        self, artifact_id: str, *, app_id: str, user_id: str, target_app_id: str,
        build_registry_id: str, archive_bytes: bytes, archive_sha256: str, image_id: str,
        validation_key: str | None = None,
    ) -> PreviewSessionState:
        """Internal, offline candidate boot. The caller has authenticated this owner/build."""
        if not all(is_valid_artifact_id(value) for value in (artifact_id, app_id, target_app_id, build_registry_id)) or not user_id:
            raise ValueError("Invalid preview identity")
        if not isinstance(image_id, str) or not _SHA256_RE.fullmatch(image_id):
            raise ValueError("Sealed preview requires a trusted image ID")
        if validation_key is not None:
            from mozaiksai.core.sandbox.preview_identity import validate_key

            validate_key(validation_key)
        files = _sealed_archive_files(
            archive_bytes, archive_sha256, target_app_id, require_auth=validation_key is not None,
        )
        provider, adapter = self._selected_provider()
        if provider != "docker" or not isinstance(adapter, _SealedCandidateStager):
            raise RuntimeError("Sealed preview requires the local Docker sandbox adapter")
        identity = dict(
            artifact_id=artifact_id, app_id=app_id, user_id=user_id,
            target_app_id=target_app_id, build_registry_id=build_registry_id, provider=provider,
            sealed_archive_sha256=archive_sha256, sealed_image_id=image_id,
        )
        return await self._create(identity, cast(SandboxPort, adapter), sealed_files=files, validation_key=validation_key)

    async def _create(
        self, identity: dict[str, str], adapter: SandboxPort, *,
        sealed_files: dict[str, bytes] | None = None, validation_key: str | None = None,
    ) -> PreviewSessionState:
        await self.cleanup()
        keycloak_cleanup_grace = (
            sealed_files is None and identity["provider"] == "docker" and keycloak_preview_registration_configured()
        )
        provider_ttl = self._ttl_minutes * 60 + (_KEYCLOAK_CLEANUP_GRACE_SECONDS if keycloak_cleanup_grace else 0)
        reservation = await self._store.reserve(
            identity, max_sessions=self._max_sessions, max_owner_sessions=self._max_owner_sessions,
            max_pending=self._max_pending, queue_seconds=self._queue_seconds,
            ttl_seconds=self._ttl_minutes * 60,
        )
        sandbox_id = reservation["sandbox_id"]
        wait_deadline = time.monotonic() + self._queue_seconds
        try:
            while True:
                record = await self._store.get(sandbox_id)
                if record is None:
                    raise PreviewCapacityError("Preview queue expired; try again")
                if record["phase"] == "active":
                    state = PreviewSessionState.from_record(record)
                    if state.status == "error" or self._is_expired(state):
                        await self.stop(sandbox_id)
                        return await self._create(identity, adapter, sealed_files=sealed_files, validation_key=validation_key)
                    if validation_key is not None:
                        # Test keys are per-run and never enter the persisted preview identity.
                        raise ValueError("Authenticated validation requires a fresh sealed preview")
                    if state.journey_instance or (journey_preview.enabled() and sealed_files is None):
                        return await self._ensure_alive(sandbox_id)
                    return state
                allocation = None
                if record["phase"] == "queued":
                    try:
                        allocation = await self._store.try_allocate(
                            sandbox_id, max_parallel_creates=self._max_parallel_creates,
                            provider_deadline=_utcnow() + timedelta(seconds=provider_ttl + self._allocation_timeout_seconds),
                        )
                    except KeyError as exc:
                        await self._store.abandon_queued(sandbox_id)
                        raise PreviewCapacityError("Preview queue expired; try again") from exc
                if allocation is not None:
                    return await self._allocate(
                        allocation, adapter, sealed_files=sealed_files, validation_key=validation_key,
                        provider_ttl=provider_ttl, keycloak_cleanup_grace=keycloak_cleanup_grace,
                    )
                if time.monotonic() >= wait_deadline:
                    await self._store.abandon_queued(sandbox_id)
                    raise PreviewCapacityError("Preview capacity is busy; stop an existing preview or try again shortly")
                await asyncio.sleep(self._poll_seconds)
        except asyncio.CancelledError:
            # A disconnected caller cannot cancel another worker's paid allocation.
            await self._store.abandon_queued(sandbox_id)
            raise

    async def _allocate(
        self, allocation: dict[str, Any], adapter: SandboxPort, *,
        sealed_files: dict[str, bytes] | None, validation_key: str | None, provider_ttl: int, keycloak_cleanup_grace: bool,
    ) -> PreviewSessionState:
        sandbox_id = allocation["sandbox_id"]
        if sealed_files is not None and not isinstance(adapter, _SealedCandidateStager):
            raise RuntimeError("Sealed preview adapter lost immutable staging capability")
        token = allocation["allocation_token"]
        started = time.monotonic()
        try:
            document_only = allocation.get("preview_mode") == "document"
            envs = {}
            if sealed_files is None:
                envs = sandbox_resource_environment() if document_only else preview_resource_environment()
            async with asyncio.timeout(self._allocation_timeout_seconds):
                info = await adapter.create_session(
                    template=allocation["sealed_image_id"] if sealed_files is not None else self._template,
                    timeout_seconds=provider_ttl,
                    envs=envs,
                    metadata={
                        "purpose": "sealed_candidate_preview" if sealed_files is not None else "artifact_preview",
                        **({"preview_mode": "document"} if document_only else {}),
                        "manager_sandbox_id": sandbox_id,
                        **({"journey_instance": allocation["journey_instance"]} if allocation.get("journey_instance") else {}),
                        **({"hold_callback_until_revoked": "true"} if allocation.get("journey_instance") and keycloak_cleanup_grace else {}),
                        **{name: allocation[name] for name in ("artifact_id", "app_id", "user_id", "target_app_id", "build_registry_id")},
                    },
                )
        except (journey_preview.EmptyAllocation, journey_preview.EmptyAllocationCancelled):
            await asyncio.shield(self._store.release(sandbox_id, allocation_token=token, provider_absent=True))
            raise
        except TimeoutError as exc:
            if isinstance(exc.__cause__, journey_preview.EmptyAllocationCancelled):
                await self._store.release(sandbox_id, allocation_token=token, provider_absent=True)
            raise
        except (Exception, asyncio.CancelledError):
            # A timeout can follow successful remote allocation. The durable claim
            # continues counting against capacity until its conservative hard deadline.
            logger.warning("preview_allocation_unconfirmed sandbox=%s", sandbox_id)
            raise
        state = PreviewSessionState.from_record({
            **allocation, "phase": "active", "session_id": info.session_id,
            "keycloak_cleanup_grace": keycloak_cleanup_grace,
        })
        try:
            if sealed_files is not None:
                assert isinstance(adapter, _SealedCandidateStager)
                await adapter.stage_sealed_files(session_id=info.session_id, files=sealed_files)
                start = f"{_RUNTIME} start --app-root /workspace/app --preview-url http://127.0.0.1:3000"
                if validation_key is not None:
                    start = f"python -I -m mozaiksai.core.sandbox.preview_identity {shlex.quote(validation_key)}"
                result = await adapter.run_command(
                    session_id=info.session_id, background=True, timeout_seconds=15,
                    command=f"{start} > /tmp/mozaiks-sealed-start.log 2>&1",
                )
                if not result.success:
                    raise RuntimeError("Sealed preview runtime failed to start")
                failure = await self._startup_failure(
                    adapter, info.session_id, "--app-root /workspace/app",
                    session_deadline=started + self._ttl_minutes * 60, sealed=True,
                )
                if failure:
                    raise RuntimeError(failure)
                state.status = "running"
                state.health_checked_at = _utcnow()
            remaining_ttl = self._ttl_minutes * 60 - (time.monotonic() - started)
            if remaining_ttl <= 0:
                raise RuntimeError("Preview expired during allocation")
            state.expires_at = _utcnow() + timedelta(seconds=remaining_ttl)
            saved = await self._store.attach_session(sandbox_id, token, state.payload(), expires_at=state.expires_at)
        except (Exception, asyncio.CancelledError):
            try:
                if await adapter.terminate_session(session_id=info.session_id):
                    # Attachment can succeed before admission bookkeeping fails.
                    record = await self._store.get(sandbox_id)
                    if record and record.get("session_id"):
                        await self.stop(sandbox_id)
                    else:
                        await self._store.release(sandbox_id, allocation_token=token, provider_absent=True)
            except Exception as exc:
                logger.warning("preview_cleanup_failed sandbox=%s exception=%s", sandbox_id, type(exc).__name__)
            raise
        logger.info("preview_allocated sandbox=%s duration_seconds=%.3f", sandbox_id, time.monotonic() - started)
        return PreviewSessionState.from_record(saved)

    async def _ensure_alive(self, sandbox_id: str, *, check_journey: bool = True) -> PreviewSessionState:
        if not is_valid_sandbox_id(sandbox_id):
            raise ValueError("Invalid sandboxId")
        record = await self._store.get(sandbox_id)
        if record is None:
            raise KeyError("Sandbox not found")
        state = PreviewSessionState.from_record(record)
        if self._is_expired(state):
            await self.stop(sandbox_id)
            raise KeyError("Sandbox expired")
        if check_journey and not state.sealed_archive_sha256 and (journey_preview.enabled() or state.journey_instance):
            if not journey_preview.enabled() or state.journey_instance != await journey_preview.gateway_instance():
                raise ValueError("Preview belongs to a different qualification context")
            adapter = self._adapter("docker")
            if not await adapter.get_preview_url(session_id=self._session_id(state), port=_PREVIEW_PORT):
                raise ValueError("The qualified preview owner has stopped; stop and recreate this preview")
        return state

    async def require_owner(self, sandbox_id: str, *, app_id: str, user_id: str) -> PreviewSessionState:
        record = await self._store.get(sandbox_id)
        if record is None or record.get("preview_mode") == "document" or (record["app_id"], record["user_id"]) != (app_id, user_id):
            raise KeyError("Sandbox not found")
        # Ownership must still allow teardown when the operator gateway is gone.
        return await self._ensure_alive(sandbox_id, check_journey=False)

    async def list_for_build(
        self, *, app_id: str, user_id: str, target_app_id: str, build_registry_id: str,
    ) -> list[PreviewSessionState]:
        """Recover every owned cleanup handle without allocating or probing providers."""
        if not all(is_valid_artifact_id(value) for value in (app_id, target_app_id, build_registry_id)) or not user_id:
            raise ValueError("Invalid preview identity")
        states = await self.list_for_owner(app_id=app_id, user_id=user_id)
        return [state for state in states if (state.target_app_id, state.build_registry_id) == (target_app_id, build_registry_id)]

    async def list_for_owner(self, *, app_id: str, user_id: str) -> list[PreviewSessionState]:
        """Recover all of one owner's handles, including previews from other builds."""
        if not is_valid_artifact_id(app_id) or not user_id:
            raise ValueError("Invalid preview owner")
        states = []
        # The admission ledger is bounded. Do not truncate to today's owner quota:
        # older reservations, pending allocations and failed cleanup still count.
        for record in await self._store.list():
            if record.get("preview_mode") == "document":
                continue
            if (record["app_id"], record["user_id"]) != (app_id, user_id):
                continue
            state = PreviewSessionState.from_record(record)
            if self._is_expired(state) or (state.phase == "queued" and record["queue_deadline"] <= _utcnow()):
                state.status = "error"
                state.preview_url = None
                state.last_error = "Preview expired; stop it before starting another preview"
            elif state.preview_url and not state.sealed_archive_sha256 and (state.journey_instance or journey_preview.enabled()):
                # Recovery must preserve the owner's cleanup handle even if the local
                # operator process died. Never offer a stale browser port to a new app.
                try:
                    await self._ensure_alive(state.sandbox_id)
                except Exception:
                    state.status, state.preview_url = "error", None
                    state.last_error = "Qualified preview unavailable; stop it before starting another preview"
            states.append(state)
        return sorted(states, key=lambda state: (state.created_at, state.sandbox_id), reverse=True)

    @asynccontextmanager
    async def _operation(self, sandbox_id: str, kind: str) -> AsyncIterator[tuple[PreviewSessionState, str]]:
        token = await self._store.claim_operation(sandbox_id, kind=kind, lease_seconds=self._lease_seconds)
        owner = asyncio.current_task()
        lost = False
        completed = False

        async def heartbeat():
            nonlocal lost
            while True:
                await asyncio.sleep(self._lease_seconds / 3)
                try:
                    await self._store.renew_operation(sandbox_id, token, self._lease_seconds)
                except Exception:
                    lost = True
                    if owner is not None:
                        owner.cancel()
                    return

        renewal = asyncio.create_task(heartbeat())
        try:
            record = await self._store.get(sandbox_id)
            if record is None:
                raise KeyError("Sandbox stopped")
            yield PreviewSessionState.from_record(record), token
            if lost:
                raise PreviewLeaseLostError("Preview operation lost its database lease; recreate the preview")
            completed = True
        except asyncio.CancelledError as exc:
            if lost:
                raise PreviewLeaseLostError("Preview operation lost its database lease; recreate the preview") from exc
            raise
        finally:
            renewal.cancel()
            try:
                await renewal
            except asyncio.CancelledError:
                pass
            if not lost:
                if not completed:
                    # If a remote mutation may have completed but its durable
                    # result is unknown, retain the lease for recovery teardown.
                    try:
                        current = await self._store.get(sandbox_id)
                        completed = current is not None and current.get("status") == "error"
                    except Exception:
                        completed = False
                if completed:
                    await self._store.release_operation(sandbox_id, token)

    async def _save(self, state: PreviewSessionState, token: str) -> PreviewSessionState:
        state.last_access_at = _utcnow()
        saved = await self._store.save(state.sandbox_id, state.payload(), operation_token=token)
        await self._broadcast(state.sandbox_id, self._message(state))
        return PreviewSessionState.from_record(saved)

    def _prepare_sync(
        self, state: PreviewSessionState, files: list[dict[str, str | bytes]], deleted: list[str],
    ) -> tuple[dict[str, str | bytes], list[str], list[str], str | None, bool]:
        next_files: dict[str, str | bytes] = {}
        for entry in files:
            raw_path = entry.get("path", "")
            path = _safe_relpath(raw_path) if isinstance(raw_path, str) else None
            if path is None or not isinstance(entry.get("content"), (str, bytes)):
                raise ValueError("Invalid preview file path or content")
            if path in next_files:
                raise ValueError("Duplicate preview file path")
            next_files[path] = entry["content"]
        deleted_paths: list[str] = []
        for raw_path in deleted:
            path = _safe_relpath(raw_path)
            if path is None:
                raise ValueError("Invalid deleted preview file path")
            deleted_paths.append(path)
        destinations: dict[str, str] = {}
        for path in (*state.paths, *next_files, *deleted_paths):
            destination = app_bundle_workspace_path(path)
            if destinations.setdefault(destination, path) != path:
                raise ValueError("Conflicting preview file destinations")
        paths = sorted((set(state.paths) | set(next_files)) - set(deleted_paths))
        manifest = next_files.get("app.json", state.manifest)
        if "app.json" in deleted_paths:
            manifest = None
        if isinstance(manifest, bytes):
            manifest = manifest.decode("utf-8")
        self._validate_identity(state, manifest)
        has_requirements = state.has_requirements
        if "requirements.txt" in next_files:
            requirements = next_files["requirements.txt"]
            text = requirements.decode("utf-8") if isinstance(requirements, bytes) else requirements
            next_files["requirements.txt"] = _preview_requirements(text)
            has_requirements = bool(next_files["requirements.txt"].strip())
        if "requirements.txt" in deleted_paths:
            has_requirements = False
        self._store.validate_state({**state.payload(), "manifest": manifest, "paths": paths, "has_requirements": has_requirements})
        return next_files, deleted_paths, paths, manifest, has_requirements

    async def sync(self, sandbox_id: str, files: list[dict[str, str | bytes]], deleted: list[str]) -> None:
        state = await self._ensure_alive(sandbox_id)
        if state.preview_mode == "document":
            raise ValueError("Private document previews have no app host")
        if state.sealed_archive_sha256:
            raise ValueError("Sealed candidate source cannot be synchronized")
        async with self._operation(sandbox_id, "sync") as (state, token):
            if state.status == "error":
                raise ValueError("Preview failed; recreate the preview before syncing files")
            try:
                next_files, deleted_paths, paths, manifest, has_requirements = self._prepare_sync(state, files, deleted)
            except ValueError:
                # Validation completed before any provider mutation.
                await self._store.release_operation(sandbox_id, token)
                raise
            adapter = self._adapter(state.provider)
            try:
                if next_files:
                    await adapter.write_files(
                        session_id=self._session_id(state),
                        files={app_bundle_workspace_path(path): content for path, content in next_files.items()},
                        cwd=self._workdir(state.provider),
                    )
                for path in deleted_paths:
                    result = await adapter.run_command(
                        session_id=self._session_id(state), command=f"rm -f -- {shlex.quote(app_bundle_workspace_path(path))}",
                        cwd=self._workdir(state.provider), timeout_seconds=15,
                    )
                    if not result.success:
                        raise RuntimeError("Failed to remove a preview file")
                state.paths, state.manifest, state.has_requirements = paths, manifest, has_requirements
                state.health_checked_at = None
                await self._save(state, token)
            except (Exception, asyncio.CancelledError):
                await self._fail(state, "Preview file sync failed; recreate the preview", token)
                raise

    @staticmethod
    def _validate_identity(state: PreviewSessionState, raw_manifest: str | None) -> dict[str, Any]:
        try:
            manifest = json.loads(raw_manifest) if raw_manifest is not None else None
        except (ValueError, TypeError) as exc:
            raise ValueError("Preview requires a canonical app.json") from exc
        if manifest is None:
            raise ValueError("Preview requires a canonical app.json")
        if not isinstance(manifest, dict) or manifest.get("appId") != state.target_app_id:
            raise ValueError("Preview appId does not match the owned build target")
        return manifest

    @staticmethod
    def _session_id(state: PreviewSessionState) -> str:
        if not state.session_id:
            raise RuntimeError("Sandbox provider session missing")
        return state.session_id

    async def _remove_keycloak_client(self, state: PreviewSessionState, token: str) -> None:
        if state.keycloak_issuer is None:
            return
        registrar = resolve_keycloak_preview_registrar()
        if registrar is None or registrar.issuer != state.keycloak_issuer:
            raise KeycloakPreviewRegistrationError("Restore the Studio Keycloak registrar configuration to clean up this preview")
        await registrar.remove(sandbox_id=state.sandbox_id)
        state.keycloak_issuer = None
        await self._save(state, token)

    async def _preview_auth_environment(
        self, state: PreviewSessionState, token: str, *, adapter: SandboxPort, url: str, auth_required: object,
    ) -> dict[str, str]:
        if state.provider != "docker" or auth_required is False:
            await self._remove_keycloak_client(state, token)
            return {}
        registrar = resolve_keycloak_preview_registrar()
        if registrar is None:
            if state.keycloak_issuer is not None:
                raise KeycloakPreviewRegistrationError("Restore the Studio Keycloak registrar configuration for this preview")
            return {}
        if not state.keycloak_cleanup_grace:
            raise KeycloakPreviewRegistrationError("Start a new preview after configuring Keycloak registration")
        if auth_required is not True:
            raise ValueError("app.json.authRequired must be a boolean")
        if state.keycloak_issuer is not None and state.keycloak_issuer != registrar.issuer:
            raise KeycloakPreviewRegistrationError("Restore the original Studio Keycloak realm to clean up this preview")

        auth_path = app_bundle_workspace_path(APP_AUTH_CONFIG_PATH)
        if not any(app_bundle_workspace_path(path) == auth_path for path in state.paths):
            raise ValueError(f"app.json.authRequired=true requires {APP_AUTH_CONFIG_PATH}")
        raw = await adapter.read_file(session_id=self._session_id(state), path=f"{self._workdir(state.provider)}/{auth_path}")
        try:
            contract = validate_app_auth_contract(yaml.safe_load(raw))
        except (UnicodeError, yaml.YAMLError) as exc:
            raise ValueError(f"Cannot read valid YAML from {APP_AUTH_CONFIG_PATH}") from exc
        # Record the realm before the request so recovery can revoke a client
        # even if the worker loses the response or its operation lease.
        state.keycloak_issuer = registrar.issuer
        await self._save(state, token)
        return await registrar.register(
            sandbox_id=state.sandbox_id, target_app_id=state.target_app_id,
            preview_url=url, callback_path=contract.routes.callback,
        )

    async def _terminate_resources(self, state: PreviewSessionState, token: str) -> None:
        # Revoke the exact loopback callback before releasing its port.
        await self._remove_keycloak_client(state, token)
        if state.session_id:
            stopped = await self._adapter(state.provider).terminate_session(session_id=state.session_id)
            if not stopped:
                raise RuntimeError("Preview provider could not confirm the sandbox stopped")
            state.session_id = None

    async def _fail(self, state: PreviewSessionState, message: str, token: str) -> PreviewSessionState:
        state.status, state.last_error, state.preview_url = "error", message, None
        # Publish failure before remote teardown; an outage must retain cleanup debt.
        await self._save(state, token)
        try:
            await self._terminate_resources(state, token)
        except PreviewLeaseLostError:
            raise
        except Exception as exc:
            logger.warning("preview_cleanup_failed sandbox=%s exception=%s", state.sandbox_id, type(exc).__name__)
        return await self._save(state, token)

    async def start(self, sandbox_id: str) -> PreviewSessionState:
        state = await self._ensure_alive(sandbox_id)
        if state.preview_mode == "document":
            raise ValueError("Private document previews have no app host")
        if state.sealed_archive_sha256:
            raise ValueError("Sealed candidate runtime cannot be restarted through artifact preview")
        async with self._operation(sandbox_id, "start") as (state, token):
            if state.status == "error":
                return state
            state.status, state.preview_url, state.last_error = "starting", None, None
            await self._save(state, token)
            try:
                manifest = self._validate_identity(state, state.manifest)
                adapter = self._adapter(state.provider)
                session_id = self._session_id(state)
                stopped = await adapter.run_command(session_id=session_id, command=f"{_RUNTIME} stop", timeout_seconds=30)
                if not stopped.success:
                    return await self._fail(state, "Preview image cannot stop the canonical runtime; rebuild the configured sandbox image", token)
                if state.has_requirements:
                    install = await adapter.run_command(
                        # The disposable image uses Debian Python; permit only
                        # this sandbox user's constrained dependency install.
                        session_id=session_id, command="python -m pip install --user --break-system-packages -c /opt/mozaiks/preview-constraints.txt -r requirements.txt",
                        cwd=self._workdir(state.provider), timeout_seconds=300,
                    )
                    if not install.success:
                        return await self._fail(state, "Preview dependency installation failed", token)
                url = await adapter.get_preview_url(session_id=session_id, port=_PREVIEW_PORT)
                if not url:
                    return await self._fail(state, "Preview provider did not publish the frontend port", token)
                auth_env = await self._preview_auth_environment(
                    state, token, adapter=adapter, url=url, auth_required=manifest.get("authRequired", True),
                )
                if state.journey_instance and manifest.get("authRequired", True):
                    if not isinstance(adapter, _QualifiedPreviewAuth):
                        raise ValueError("Qualified preview owner is unavailable")
                    auth_env.update(adapter.qualified_preview_auth(session_id, {**preview_resource_environment(), **auth_env}))
                command = (
                    f"{_RUNTIME} start --app-root {shlex.quote(self._workdir(state.provider) + '/app')} "
                    f"--preview-url {shlex.quote(url)} > /tmp/mozaiks-preview-start.log 2>&1"
                )
                if state.keycloak_cleanup_grace:
                    # Keep the published port during cleanup without extending
                    # the canonical app runtime beyond the Studio deadline.
                    remaining = int((state.expires_at - _utcnow()).total_seconds())
                    if remaining <= 0:
                        return await self._fail(state, "Preview expired during startup", token)
                    command = f"timeout --kill-after=10s {remaining}s {command}"
                result = await adapter.run_command(
                    session_id=session_id, command=command, background=True,
                    envs={**auth_env, "__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS": urlsplit(url).hostname or ""},
                )
                if not result.success:
                    return await self._fail(state, "Preview runtime process failed to start", token)
                return await self._finish_start(state, _PREVIEW_PORT, url, token)
            except PreviewLeaseLostError:
                raise
            except asyncio.CancelledError:
                await self._fail(state, "Preview startup cancelled", token)
                raise
            except (ValueError, KeycloakPreviewRegistrationError) as exc:
                return await self._fail(state, str(exc), token)
            except Exception as exc:
                logger.warning("preview_start_failed sandbox=%s exception=%s", sandbox_id, type(exc).__name__)
                return await self._fail(state, "Preview startup failed; inspect the sandbox runtime logs", token)

    async def _startup_failure(
        self, adapter: SandboxPort, session_id: str, arguments: str, *, session_deadline: float, sealed: bool = False,
    ) -> str | None:
        """Wait for one confirmed probe at a time within the original startup budget."""
        label = "Sealed preview runtime" if sealed else "Preview runtime"
        deadline = min(time.monotonic() + self._startup_timeout_seconds, session_deadline)
        while (remaining := deadline - time.monotonic()) > 0:
            # Cancelling docker exec does not guarantee its in-container process
            # exited. Only a completed not-ready probe can safely be repeated.
            try:
                async with asyncio.timeout(remaining):
                    result = await adapter.run_command(
                        session_id=session_id, command=f"{_RUNTIME} check {arguments}", timeout_seconds=remaining,
                    )
            except TimeoutError:
                break
            if (reason := _reported_start_error(result)) is not None:
                return f"{label} could not start: {reason}"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if result.success:
                return None
            if result.exit_code != NOT_READY_EXIT:
                return f"{label} health check failed"
            await asyncio.sleep(min(1, remaining))
        return "Sealed preview runtime did not become healthy" if sealed else "Preview backend or frontend did not become healthy"

    async def _finish_start(self, state: PreviewSessionState, port: int, url: str, token: str) -> PreviewSessionState:
        failure = await self._startup_failure(
            self._adapter(state.provider), self._session_id(state),
            f"--port {port} --app-root {shlex.quote(self._workdir(state.provider) + '/app')}",
            session_deadline=time.monotonic() + (state.expires_at - _utcnow()).total_seconds(),
        )
        if failure:
            return await self._fail(state, failure, token)
        if self._is_expired(state):
            return await self._fail(state, "Preview expired during startup", token)
        state.preview_url, state.status, state.last_error = url, "running", None
        state.health_checked_at = _utcnow()
        return await self._save(state, token)

    async def status(self, sandbox_id: str) -> PreviewSessionState:
        state = await self._ensure_alive(sandbox_id)
        if state.status != "running" or (
            state.health_checked_at is not None
            and (_utcnow() - state.health_checked_at).total_seconds() < self._health_interval_seconds
        ):
            return state
        try:
            async with self._operation(sandbox_id, "status") as (state, token):
                if state.status != "running" or (
                    state.health_checked_at is not None
                    and (_utcnow() - state.health_checked_at).total_seconds() < self._health_interval_seconds
                ):
                    return state
                try:
                    result = await self._adapter(state.provider).run_command(
                        session_id=self._session_id(state),
                        command=f"{_RUNTIME} check --app-root {shlex.quote(self._workdir(state.provider) + '/app')}",
                        timeout_seconds=10,
                    )
                except Exception:
                    return await self._fail(state, "Preview runtime is unavailable", token)
                if not result.success:
                    return await self._fail(state, "Preview runtime is no longer healthy", token)
                state.health_checked_at = _utcnow()
                return await self._save(state, token)
        except PreviewOperationBusy:
            return await self._ensure_alive(sandbox_id)

    async def stop(self, sandbox_id: str) -> None:
        record = await self._store.get(sandbox_id)
        if record is None:
            return
        if record["phase"] == "queued":
            await self._store.abandon_queued(sandbox_id)
            return
        if record["phase"] == "provisioning":
            if _utcnow() < record["expires_at"]:
                raise PreviewOperationBusy("Preview allocation is in progress; retry shortly")
            if record.get("journey_instance"):
                stopped = await self._adapter("docker").terminate_session(session_id=journey_preview.allocation_handle(sandbox_id))
                if not stopped:
                    raise RuntimeError("Qualified preview cleanup is still pending")
            await self._store.release(sandbox_id, allocation_token=record["allocation_token"])
        else:
            async with self._operation(sandbox_id, "stop") as (state, token):
                state.status, state.preview_url, state.last_error = "error", None, "Preview cleanup pending"
                await self._save(state, token)
                await self._terminate_resources(state, token)
                await self._store.release(sandbox_id, operation_token=token, provider_absent=True)
        await self._broadcast(sandbox_id, {
            "type": "status", "status": "error", "lastError": "Preview stopped", "previewUrl": None,
        })
        await self._close_websockets(sandbox_id)

    async def cleanup(self, *, expired_only: bool = True) -> None:
        for record in await self._store.list():
            if record["phase"] == "queued":
                if not expired_only or record["queue_deadline"] <= _utcnow():
                    await self._store.abandon_queued(record["sandbox_id"])
                continue
            operation = record.get("operation") or {}
            interrupted = operation.get("expires_at") is not None and operation["expires_at"] <= _utcnow()
            if expired_only and record.get("status") != "error" and record["expires_at"] > _utcnow() and not interrupted:
                continue
            try:
                await self.stop(record["sandbox_id"])
            except PreviewOperationBusy:
                continue
            except Exception as exc:
                logger.warning("preview_cleanup_failed sandbox=%s exception=%s", record["sandbox_id"], type(exc).__name__)

    async def _maintenance_loop(self) -> None:
        cleanup_at = 0.0
        while True:
            try:
                await self.refresh_websockets()
                if time.monotonic() >= cleanup_at:
                    await self.cleanup()
                    cleanup_at = time.monotonic() + 15
            except Exception as exc:
                logger.warning("preview_maintenance_failed exception=%s", type(exc).__name__)
            await asyncio.sleep(1)

    async def close(self) -> None:
        for sandbox_id in list(self._ws_clients):
            await self._close_websockets(sandbox_id)


@asynccontextmanager
async def preview_sessions_lifespan(_app):
    manager = get_artifact_preview_sessions()
    task = asyncio.create_task(manager._maintenance_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        # Running previews belong to durable records, not this worker's lifetime.
        await manager.close()


_manager: ArtifactPreviewSessionManager | None = None


def get_artifact_preview_sessions() -> ArtifactPreviewSessionManager:
    global _manager
    if _manager is None:
        _manager = ArtifactPreviewSessionManager()
    return _manager


__all__ = [
    "ArtifactPreviewSessionManager", "PreviewSessionState", "get_artifact_preview_sessions",
    "is_valid_artifact_id", "is_valid_sandbox_id", "resolve_preview_provider",
    "PreviewCapacityError", "preview_sessions_lifespan",
]
