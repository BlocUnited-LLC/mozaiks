"""Open a qualified local preview in its own ephemeral, constrained Chromium profile."""

from __future__ import annotations

import argparse
import asyncio
import re
import subprocess
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mozaiksai.core.adapters.local_docker_cli import _docker_cli_env, _docker_prefix
from mozaiksai.core.sandbox._journey_preview_worker import FRONTEND_PORT
from mozaiksai.core.sandbox.journey_browser import chromium_options
from mozaiksai.core.sandbox.journey_preview import allocation_handle


def browser_endpoints(sandbox_id: str) -> tuple[str, str]:
    handle = allocation_handle(sandbox_id)
    with tempfile.TemporaryDirectory(prefix="mozaiks-preview-viewer-") as config:
        def docker(*args):
            return subprocess.check_output([*_docker_prefix(config), *args], env=_docker_cli_env(), text=True).strip()

        fmt = '{{index .Config.Labels "mozaiks.journey.preview"}} {{index .Config.Labels "mozaiks.journey.browser-proxy-port"}} {{.State.Running}}'
        owner, port, active = docker("inspect", "--format", fmt, handle + "-origin").split()
        binding = docker("port", handle + "-origin", str(FRONTEND_PORT))
    if owner != handle or active != "true" or not re.fullmatch(r"127[.]0[.]0[.]1:[0-9]{1,5}", binding):
        raise ValueError("The qualified preview has no active loopback origin")
    proxy = f"socks5://127.0.0.1:{int(port)}"
    return "http://" + binding, proxy


async def open_preview(sandbox_id):
    from playwright.async_api import async_playwright

    url, proxy = browser_endpoints(sandbox_id)
    with tempfile.TemporaryDirectory(prefix="mozaiks-browser-home-") as home:
        options = chromium_options(proxy, profile_home=home)
        async with async_playwright() as playwright:
            await _view(playwright, url, options)


async def _view(playwright, url, options):
    browser = await playwright.chromium.launch(headless=False, **options)
    try:
        closed = asyncio.Event()
        browser.on("disconnected", lambda *_: closed.set())
        context = await browser.new_context(service_workers="block")
        page = await context.new_page()
        page.on("close", lambda *_: closed.set())
        await page.goto(url)
        await closed.wait()
    finally:
        await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sandbox_id")
    asyncio.run(open_preview(parser.parse_args().sandbox_id))
