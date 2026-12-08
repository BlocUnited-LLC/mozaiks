"""Clean exact previews for the registered Reading List fixture before stopping its realm."""
import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path

import httpx

from mozaiksai.core.sandbox.keycloak_registration import resolve_keycloak_preview_registrar
from mozaiksai.core.sandbox.preview_sessions import MongoPreviewStore, get_artifact_preview_sessions


async def cleanup(path):
    saved = json.loads(path.read_text())
    store = MongoPreviewStore()
    def owns(row):
        return (row["app_id"] == saved["appId"] and row["artifact_id"] == saved["artifactId"]
                and row["build_registry_id"] == saved["buildRegistryId"] and row["provider"] == "docker")
    owned = [row for row in await store.list() if owns(row)]
    registrar = resolve_keycloak_preview_registrar()
    assert registrar is not None
    async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
        await registrar._authenticate(client)
        for row in owned:
            session = row.get("session_id")
            if session:
                assert re.fullmatch(r"[0-9a-f]{64}", session)
            await get_artifact_preview_sessions().stop(row["sandbox_id"])
            assert await registrar._lookup(client, row["sandbox_id"]) is None
            if session:
                live = subprocess.check_output(
                    ["docker", "ps", "-aq", "--no-trunc", "--filter", f"id={session}"], text=True, timeout=5)
                assert not live.strip()
    assert not any(owns(row) for row in await store.list())
    print(json.dumps({"phase": "reading_preview_cleanup", "exact_absence": True, "sessions_checked": len(owned)}))


if __name__ == "__main__":
    try:
        asyncio.run(cleanup(Path(sys.argv[1])))
    except Exception as exc:
        print(json.dumps({"phase": "reading_preview_cleanup", "exact_absence": False,
                          "failure_type": type(exc).__name__}))
        raise SystemExit(1) from None
