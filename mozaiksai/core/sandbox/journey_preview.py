"""Scoped transports between one networkless Docker preview and Studio's existing journey."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from mozaiksai.core.adapters.llm_fallback import DEFAULT_MODEL_CALL_TIMEOUT_SECONDS
from mozaiksai.core.adapters.local_docker_cli import _docker_cli_env, _docker_prefix
from mozaiksai.core.sandbox import journey_browser
from mozaiksai.core.sandbox._journey_preview_worker import (
    FRONTEND_PORT,
    JWKS_PATH,
    LENGTH,
    MAX_BODY,
    REPLY,
)

_LABEL = "mozaiks.journey.preview"
_HANDLE = re.compile(r"mz-journey-[a-f0-9]{32}")
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
_WORKER = Path(__file__).with_name("_journey_preview_worker.py")
_PUBLIC_ENV = {
    "MOZAIKS_WEB_SHELL_PATH", "MOZAIKS_CHAT_UI_PATH", "MOZAIKS_FACTORY_APP_PATH", "VITE_MOZAIKS_PREVIEW",
    "AUTH_ENABLED", "AUTH_PROVIDER", "AUTH_ANON_ACCESS", "AUTH_AUDIENCE", "AUTH_ISSUER", "AUTH_JWKS_URL",
    "AUTH_ACCESS_TOKEN_TYPE_CLAIM", "AUTH_ACCESS_TOKEN_TYPE_VALUE", "MOZAIKS_OIDC_AUTHORITY",
    "MOZAIKS_OIDC_DISCOVERY_URL", "VITE_OIDC_AUTHORITY", "VITE_OIDC_CLIENT_ID", "VITE_OIDC_DISCOVERY_URL",
    "VITE_OIDC_REDIRECT_URI", "VITE_OIDC_SCOPE",
}


def enabled() -> bool:
    return "MOZAIKS_JOURNEY_GATEWAY_BASE_URL" in os.environ


def is_handle(value: str) -> bool:
    return bool(_HANDLE.fullmatch(value))


def allocation_handle(sandbox_id: str) -> str:
    handle = f"mz-journey-{sandbox_id}"
    if not is_handle(handle):
        raise ValueError("Invalid journey preview allocation")
    return handle


def _gateway() -> tuple[str, str, int]:
    from mozaiksai.core.adapters.llm_fallback import (
        apply_journey_output_limit,
        journey_responses_base_url,
    )

    token = os.getenv("JOURNEY_GATEWAY_TOKEN", "")
    provider = {"model": "gpt-6-luna", "api_type": "openai", "api_key": token}
    url = journey_responses_base_url(provider, responses=True, configured_url=None, provider_count=1)
    if (not url or os.getenv("LLM_PRIMARY_API_TYPE") != "openai"
            or os.getenv("LLM_USE_RESPONSES_API", "").lower() != "true" or os.getenv("LLM_REASONING_EFFORT") != "medium"
            or any(os.getenv(key) != token for key in ("OPENAI_API_KEY", "LLM_PRIMARY_API_KEY"))):
        raise ValueError("Qualification requires Studio's explicit Luna Responses profile and local credential")
    limit: dict[str, int] = {}
    apply_journey_output_limit(limit)
    return url, token, limit["max_output_tokens"]


async def gateway_instance() -> str:
    from mozaiksai.core.adapters.llm_fallback import journey_headers

    url, token, limit = _gateway()
    pin = journey_headers()
    async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
        response = await client.get(url.removesuffix("/v1") + "/_mozaiks/journey", headers={"Authorization": f"Bearer {token}", **pin})
    response.raise_for_status()
    info = response.json()
    instance = info.get("instance")
    if (info.get("model") != "gpt-6-luna" or info.get("max_output_tokens") != limit
            or not isinstance(instance, str) or instance != pin["X-Mozaiks-Journey-Instance"]):
        raise ValueError("Studio's active gateway does not match the preview profile")
    return instance


def _issuer_keys(settings: dict[str, str]) -> str:
    # The preview cannot specify a host, account, path or headers. Studio's trusted
    # local OIDC issuer is the sole source. A Docker-only name may alias that issuer.
    issuer = settings.get("AUTH_ISSUER", "").rstrip("/")
    url = urlsplit(issuer)
    if (url.scheme not in {"http", "https"} or url.hostname not in {"127.0.0.1", "::1", "localhost"}
            or url.username is not None or url.password is not None or url.query or url.fragment
            or not re.fullmatch(r"(?:/realms/[A-Za-z0-9_-]+)?", url.path)):
        raise ValueError("Qualified app authentication requires an operator-configured local OIDC issuer")
    suffix = "/protocol/openid-connect/certs" if url.path else "/.well-known/jwks.json"
    expected = issuer + suffix
    configured = urlsplit(settings.get("AUTH_JWKS_URL") or expected)
    if (configured.scheme != url.scheme or configured.port != url.port or configured.path != url.path + suffix
            or configured.hostname not in {url.hostname, "host.docker.internal"} or configured.query or configured.fragment
            or configured.username is not None or configured.password is not None):
        raise ValueError("The verification keys must belong to the configured local preview issuer")
    return expected


async def _bounded(response, limit):
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) + len(chunk) > limit:
            raise ValueError("Qualified preview response exceeded its size bound")
        data.extend(chunk)
    return bytes(data)


async def _public_keys(url):
    if not url:
        return 503, False, b"{}"
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client, client.stream("GET", url) as response:
            response.raise_for_status()
            keys = json.loads(await _bounded(response, 65_536))["keys"]
        public = []
        for key in keys:
            if key.get("kty") == "RSA" and key.get("use", "sig") == "sig":
                fields = {k: key[k] for k in ("kid", "kty", "n", "e")}
                if any(not isinstance(value, str) or not value for value in fields.values()):
                    raise ValueError("Invalid public signing key")
                if isinstance(key.get("alg"), str):
                    fields["alg"] = key["alg"]
                public.append(fields)
        if public:
            return 200, False, json.dumps({"keys": public}).encode()
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return 503, False, b"{}"


@asynccontextmanager
async def _exec(handle, *mode):
    with tempfile.TemporaryDirectory(prefix="mozaiks-journey-docker-") as config:
        proc = await asyncio.create_subprocess_exec(
            *_docker_prefix(config), "exec", "-i", handle, "python3", "-ISu", "-c", _WORKER.read_text("utf-8"), *mode,
            env=_docker_cli_env(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            yield proc
        finally:
            proc.stdin.close()
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            await proc.wait()


async def _copy(reader, writer):
    while data := await reader.read(65_536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()
    else:
        writer.close()


class PreviewChannel:
    def __init__(self, handle, port):
        self.handle = handle
        self.port = port
        self.origin_port: int | None = None
        self.keys_url: str | None = None
        self.server: asyncio.Server | None = None
        self.connections: set[asyncio.Task] = set()
        self.model: asyncio.Task | None = None

    async def serve_browser(self, reader, writer):
        task = asyncio.current_task()
        # A browser can use keep-alive and WebSockets; limit simultaneous Docker CLI children.
        if len(self.connections) >= 16:
            writer.close()
            return
        self.connections.add(task)
        try:
            async with asyncio.timeout(5):
                target = await journey_browser.requested_origin(reader, writer)
            if self.origin_port and target == ("127.0.0.1", self.origin_port):
                async with _exec(self.handle, "browser") as proc:
                    await journey_browser.reply(writer, 0)
                    await self._bridge(reader, writer, proc.stdout, proc.stdin)
            elif self.keys_url and target == journey_browser.origin(self.keys_url):
                # No general proxy. No DNS lookup from a browser-supplied name.
                host, port = journey_browser.origin(self.keys_url)
                upstream, peer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
                try:
                    await journey_browser.reply(writer, 0)
                    await self._bridge(reader, writer, upstream, peer)
                finally:
                    peer.close()
            elif target is not None:
                await journey_browser.reply(writer, 2)
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, ExceptionGroup):
            pass
        finally:
            writer.close()
            self.connections.discard(task)

    @staticmethod
    async def _bridge(reader, writer, upstream, peer):
        async with asyncio.TaskGroup() as group:
            inbound = group.create_task(_copy(reader, peer))
            await _copy(upstream, writer)
            inbound.cancel()

    async def serve_model(self, url, token, instance, ready):
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "X-Mozaiks-Journey-Instance": instance}
        try:
            # The gateway queues requests and buffers the provider's entire reply.
            timeout = httpx.Timeout(10, read=DEFAULT_MODEL_CALL_TIMEOUT_SECONDS)
            async with _exec(self.handle, "model", str(self.port)) as proc, httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
                if await proc.stdout.readexactly(1) != b"R":
                    raise RuntimeError("Preview model listener did not start")
                if not ready.done():
                    ready.set_result(None)
                while True:
                    size, = LENGTH.unpack(await proc.stdout.readexactly(LENGTH.size))
                    if size > MAX_BODY:
                        raise ValueError("Invalid model request frame")
                    if size:
                        body = await asyncio.wait_for(proc.stdout.readexactly(size), 10)
                        async with client.stream("POST", url + "/responses", content=body, headers=headers) as response:
                            data = await _bounded(response, MAX_BODY)
                            status = response.status_code
                            stream = response.headers.get("content-type", "").split(";")[0] == "text/event-stream"
                    else:
                        status, stream, data = await _public_keys(self.keys_url)
                    proc.stdin.write(REPLY.pack(status, int(stream), len(data)) + data)
                    await proc.stdin.drain()
        except (OSError, ValueError, RuntimeError, httpx.HTTPError, asyncio.IncompleteReadError):
            pass
        finally:
            if not ready.done():
                ready.set_exception(RuntimeError("Preview model listener unavailable"))
            if self.server:
                self.server.close()
            for connection in tuple(self.connections):
                connection.cancel()

    async def start(self, url, token, instance):
        ready = asyncio.get_running_loop().create_future()
        self.model = asyncio.create_task(self.serve_model(url, token, instance, ready))
        await asyncio.wait_for(ready, 10)
        self.server = await asyncio.start_server(self.serve_browser, "127.0.0.1", 0)
        if self.model.done():
            raise RuntimeError("Preview model listener stopped during startup")

    def proxy_port(self) -> int:
        if not self.server or not self.server.is_serving() or not self.model or self.model.done():
            raise ValueError("The qualified preview owner is unavailable")
        return int(self.server.sockets[0].getsockname()[1])

    def browser_url(self):
        if self.origin_port and self.server and self.server.is_serving() and self.model and not self.model.done():
            return f"http://127.0.0.1:{self.origin_port}"
        return None

    async def close(self):
        if self.server:
            self.server.close()
        tasks = [*self.connections, *([self.model] if self.model else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.server:
            await self.server.wait_closed()


class EmptyAllocation(ValueError):
    """No container was submitted or all acknowledged resources were removed."""


class EmptyAllocationCancelled(asyncio.CancelledError):
    """Cancellation after verified absence; the owner slot can be released."""


class JourneyPreviews:
    def __init__(self, run: Callable[..., Awaitable[tuple[int, str, str]]]):
        self.run = run
        self.channels: dict[str, PreviewChannel] = {}

    async def _command(self, *args: str, timeout: float = 25) -> str:
        code, output, _ = await self.run(["docker", *args], timeout=timeout)
        if code:
            raise RuntimeError(f"Qualified preview Docker {args[0]} failed")
        return output.strip()

    async def create(self, *, image: str, metadata, envs, ttl: int) -> str:
        handle = allocation_handle(metadata.get("manager_sandbox_id", ""))
        if handle in self.channels:
            raise RuntimeError("Preview allocation is already active")
        try:
            if not _DIGEST.fullmatch(image) or envs.keys() - _PUBLIC_ENV or not 0 < ttl <= 86_400:
                raise ValueError("Qualification requires a pinned local image, bounded lifetime and public preview settings")
            instance = metadata.get("journey_instance")
            if instance != await gateway_instance():
                raise ValueError("Preview allocation differs from the active Studio gateway")
            url, token, limit = _gateway()
            port = urlsplit(url).port
            if port in {FRONTEND_PORT, 8000, 27017}:
                raise ValueError("The meter port conflicts with a preview application port")
            child_token = secrets.token_urlsafe(32)
            local_url = f"http://127.0.0.1:{port}/v1"
            env = {**envs, "MOZAIKS_JOURNEY_ALLOWANCE_ID": instance, "MOZAIKS_JOURNEY_GATEWAY_BASE_URL": local_url, "JOURNEY_GATEWAY_TOKEN": child_token,
                   "OPENAI_API_KEY": child_token, "LLM_PRIMARY_API_KEY": child_token, "LLM_PRIMARY_API_TYPE": "openai",
                   "LLM_PRIMARY_MODEL": "gpt-6-luna", "LLM_USE_RESPONSES_API": "true", "LLM_REASONING_EFFORT": "medium",
                   "LLM_MAX_TOKENS": str(limit), "OPENAI_BASE_URL": local_url, "LLM_PRIMARY_BASE_URL": local_url,
                   "MOZAIKS_LLM_CONFIG_SKIP_MONGO": "1", "PYTHON_DOTENV_DISABLED": "1"}
            # Never read image environment values. The pinned operator image supplies the sandbox user.
            fmt = '{{.Config.User}} {{len .Config.Volumes}}\n{{range .Config.Env}}{{println (index (split . "=") 0)}}{{end}}'
            metadata_lines = (await self._command("image", "inspect", "--format", fmt, image)).splitlines()
            safe_names = {"PATH", "LANG", "LC_ALL", "HOME", "NODE_VERSION", "YARN_VERSION", "PYTHON_VERSION", "PYTHONUNBUFFERED",
                          "PYTHONDONTWRITEBYTECODE", "PIP_DISABLE_PIP_VERSION_CHECK", "LOGS_BASE_DIR", *_PUBLIC_ENV}
            if not metadata_lines or metadata_lines[0] != "sandbox 0" or set(metadata_lines[1:]) - safe_names:
                raise ValueError("Qualification requires a credential-free sandbox image with no declared volumes")
        except asyncio.CancelledError as exc:
            raise EmptyAllocationCancelled() from exc
        except Exception as exc:
            message = str(exc) if isinstance(exc, ValueError) else "Qualified preview preflight failed"
            raise EmptyAllocation(message) from exc
        channel = PreviewChannel(handle, port)
        self.channels[handle] = channel
        awaiting_docker_create = True
        try:
            await self._command("run", "-d", "--rm", "--no-healthcheck", "--pull=never", "--init", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                                "--name", handle, "--network=none", "--user=sandbox", "--pids-limit=512", "--memory=2g", "--cpus=2",
                                "-w", "/workspace", "--label", f"{_LABEL}={handle}", "--label", "mozaiks.sandbox=true",
                                "--label", "mozaiks.preview=" + metadata["manager_sandbox_id"],
                                *(item for key, value in env.items() for item in ("-e", f"{key}={value}")),
                                "--entrypoint", "/bin/sleep", image, str(ttl))
            awaiting_docker_create = False
            await channel.start(url, token, instance)
            # Docker holds the exact OIDC callback port across Studio/transport loss.
            # The holder never runs an app or listens on any port. Only the managed
            # browser proxy maps this origin to the networkless container.
            # A registered callback can outlive the app and a Studio/issuer outage.
            # Its inert holder is released only by the durable revocation-before-stop path.
            origin_lifetime = "infinity" if metadata.get("hold_callback_until_revoked") == "true" else str(ttl)
            awaiting_docker_create = True
            await self._command("run", "-d", "--rm", "--no-healthcheck", "--pull=never", "--network=bridge", "--read-only",
                                "--user=sandbox", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=8",
                                "--memory=32m", "--name", handle + "-origin", "--label", f"{_LABEL}={handle}",
                                "--label", f"mozaiks.journey.browser-proxy-port={channel.proxy_port()}",
                                "-p", f"127.0.0.1:0:{FRONTEND_PORT}", "--entrypoint", "/bin/sleep", image, origin_lifetime)
            awaiting_docker_create = False
            bound = await self._command("port", handle + "-origin", str(FRONTEND_PORT))
            match = re.fullmatch(r"127[.]0[.]0[.]1:([0-9]{1,5})", bound)
            if not match or not 0 < int(match[1]) < 65536:
                raise RuntimeError("Docker did not reserve an exclusive loopback browser origin")
            channel.origin_port = int(match[1])
            return handle
        except (Exception, asyncio.CancelledError) as exc:
            absent = await asyncio.shield(self.stop(handle))
            if awaiting_docker_create or not absent:
                raise
            if isinstance(exc, asyncio.CancelledError):
                raise EmptyAllocationCancelled() from exc
            raise EmptyAllocation("Qualified preview startup failed and its resources were removed") from exc

    def browser_url(self, handle):
        channel = self.channels.get(handle)
        return channel.browser_url() if channel else None

    def auth_environment(self, handle: str, settings: dict[str, str]) -> dict[str, str]:
        channel = self.channels.get(handle)
        if not channel or not channel.browser_url():
            raise ValueError("The qualified preview owner is no longer running")
        keys_url = _issuer_keys(settings)
        if journey_browser.origin(keys_url)[1] in {channel.port, channel.origin_port, channel.proxy_port()}:
            raise ValueError("The local issuer must have its own exclusive origin")
        channel.keys_url = keys_url
        return {"AUTH_JWKS_URL": f"http://127.0.0.1:{channel.port}{JWKS_PATH}"}

    async def stop(self, handle: str) -> bool:
        if not is_handle(handle):
            raise ValueError("Invalid qualification cleanup handle")
        channel = self.channels.pop(handle, None)
        if channel:
            await channel.close()
        matches = ["ps", "-aq", "--no-trunc", "--filter", f"label={_LABEL}={handle}", "--filter", f"name=^/{handle}(-origin)?$"]
        for container in (await self._command(*matches)).splitlines():
            await self.run(["docker", "stop", "-t", "1", container], timeout=12)
        for _ in range(25):
            if not await self._command(*matches):
                return True
            await asyncio.sleep(0.1)
        return False
