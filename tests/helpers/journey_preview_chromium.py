"""Chromium proof for the qualified local preview. All inputs are synthetic test data."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

from playwright.sync_api import sync_playwright

# Invocation is a fresh interpreter for this exact checkout, optionally carrying
# Playwright independently of the Python environment used by the Docker tests.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from mozaiksai.core.sandbox.journey_browser import chromium_options


def run(data):
    base, issuer = data["url"], data["issuer"]
    key = ":".join(["mozaiks", "research-ops", "research-browser", quote(issuer + "/.well-known/openid-configuration", safe=""), "session"])
    session = {"accessToken": data["token"], "expiresAt": 4_102_444_800_000,
               "user": {"id": "reader", "name": "Fixture Reader", "roles": []}}
    with tempfile.TemporaryDirectory(prefix="mozaiks-browser-test-") as home, sync_playwright() as playwright:
        options = chromium_options(data["proxy"], profile_home=home)
        binary = os.environ.get("MOZAIKS_QUALIFICATION_CHROMIUM")
        browser = playwright.chromium.launch(headless=True, executable_path=binary or None, **options)
        try:
            context = browser.new_context(service_workers="block")
            # Deliberately preissued signed session. All application APIs and
            # WebSockets use the real backend and issuer verification path.
            context.add_init_script("if(location.origin===" + json.dumps(base) + "){sessionStorage.setItem(" +
                                    json.dumps(key) + "," + json.dumps(json.dumps(session)) + ");}")
            page = context.new_page()
            page.set_default_timeout(45_000)
            response = page.goto(base + "/research", wait_until="domcontentloaded")
            assert response and response.status == 200
            heading = page.get_by_role("heading", name="Research workspace", exact=True)
            heading.wait_for()
            identity = page.evaluate("""async token => {const r=await fetch('/api/me',{headers:{Authorization:'Bearer '+token}});
                const v=await r.json(); return [r.status,v.user_id??v.id??v.user?.id];}""", data["token"])
            assert identity == [200, "reader"]
            page.reload(wait_until="domcontentloaded")
            heading.wait_for()
            # No Playwright request/response mocks. At this owned recipient both
            # attempts must fail before a socket arrives, even on another loopback port.
            denied = page.evaluate("""async origin => {
              const http = await fetch(origin+'/fixture',{mode:'no-cors'}).then(()=>false,()=>true);
              const ws = await new Promise(resolve=>{const w=new WebSocket(origin.replace('http:', 'ws:')+'/fixture');
                const t=setTimeout(()=>{w.close();resolve(false)},5000);
                w.onerror=()=>{clearTimeout(t);resolve(true)}; w.onopen=()=>{clearTimeout(t);w.close();resolve(false)};});
              return [http,ws];}""", data["denied_origin"])
            assert denied == [True, True]
            frames = []
            def websocket(ws):
                def receive(message):
                    try:
                        event = json.loads(message).get("type")
                        if event:
                            frames.append(event)
                    except (ValueError, TypeError, AttributeError):
                        pass
                ws.on("framereceived", receive)
            page.on("websocket", websocket)
            with page.expect_response(lambda res: res.url.endswith("/api/workflows/trigger") and res.request.method == "POST") as triggered:
                page.get_by_role("button", name="Start workflow", exact=True).click()
            assert triggered.value.status == 200
            from time import monotonic
            deadline = monotonic() + 45
            while "chat.run_complete" not in frames and monotonic() < deadline:
                page.wait_for_timeout(100)
            assert "chat.run_complete" in frames, frames
            return {"chromium": browser.version, "page": "/research", "action": "Start workflow", "status": 200,
                    "reader": "reader", "reloaded": True, "denied_http_and_websocket": denied,
                    "terminal": "chat.run_complete", "session": "preissued signed fixture"}
        finally:
            browser.close()


if __name__ == "__main__":
    print(json.dumps(run(json.load(sys.stdin))))
