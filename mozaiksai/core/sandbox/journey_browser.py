"""Loopback-only SOCKS handshake for a qualified generated-app browser."""

from __future__ import annotations

import ipaddress
import os
import struct
from urllib.parse import urlsplit


async def requested_origin(reader, writer) -> tuple[str, int] | None:
    """Accept one SOCKS5 CONNECT. An ordinary direct HTTP client receives no app content."""
    version, count = await reader.readexactly(2)
    if version != 5 or not count or 0 not in await reader.readexactly(count):
        return None
    writer.write(b"\x05\x00")
    await writer.drain()
    version, command, reserved, kind = await reader.readexactly(4)
    if (version, command, reserved) != (5, 1, 0):
        return None
    if kind == 3:
        size = (await reader.readexactly(1))[0]
        host = (await reader.readexactly(size)).decode("ascii").lower()
    elif kind in {1, 4}:
        host = str(ipaddress.ip_address(await reader.readexactly(4 if kind == 1 else 16)))
    else:
        return None
    port, = struct.unpack("!H", await reader.readexactly(2))
    return host, port


async def reply(writer, status):
    writer.write(bytes([5, status, 0, 1, 0, 0, 0, 0, 0, 0]))
    await writer.drain()


def origin(url: str) -> tuple[str, int]:
    parsed = urlsplit(url)
    if parsed.hostname not in {"localhost", "::1", "127.0.0.1"} or parsed.scheme not in {"http", "https"}:
        raise ValueError("The qualified browser requires a local origin")
    return parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def chromium_options(proxy_url: str, *, profile_home: str) -> dict:
    parsed = urlsplit(proxy_url)
    if (parsed.scheme != "socks5" or parsed.hostname != "127.0.0.1" or not parsed.port or parsed.netloc != f"127.0.0.1:{parsed.port}"
            or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("The qualified browser requires its preview's loopback proxy")
    allowed = ("PATH", "SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR", "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "LANG")
    env = {name: os.environ[name] for name in allowed if name in os.environ}
    env.update(HOME=profile_home, USERPROFILE=profile_home)
    return {"env": env, "proxy": {"server": proxy_url, "bypass": "<-loopback>"}, "args": [
        "--disable-background-networking", "--disable-component-update", "--disable-quic",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--disable-blink-features=WebRTC",
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
    ]}
