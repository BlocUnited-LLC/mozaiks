"""Test-only supervisor. Verify both saved IDs before touching preview sessions."""

import asyncio
import json
import re
import stat
import subprocess
import sys
from pathlib import Path

import httpx
from portable_pair import archive_digest, require, verify_pair

from mozaiksai.core.artifacts import get_artifact_store
from mozaiksai.core.sandbox.keycloak_registration import resolve_keycloak_preview_registrar
from mozaiksai.core.sandbox.preview_sessions import MongoPreviewStore, get_artifact_preview_sessions


async def clean_pair(pair, *, artifacts, sessions, stop, registration_absent, container_absent, observed=()):
    target, host, owner, registry = (pair[key] for key in ("target", "host", "owner", "registry"))
    require(all(isinstance(key, str) and key for key in (target, host, owner, registry)))
    ids = [pair[key]["id"] for key in ("parent", "child")]
    require(len(set(ids)) == 2 and all(isinstance(key, str) and key for key in ids))
    records = [await artifacts.get_build_record(app_id=target, build_record_id=key) for key in ids]
    require(all(record is not None and record.id == key for record, key in zip(records, ids, strict=True)))
    verify_pair(*records, target=target, owner=owner, registry=registry)
    require(all(archive_digest(record) == pair[key]["sha256"]
                for record, key in zip(records, ("parent", "child"), strict=True)))

    def in_scope(row):
        return row.get("artifact_id") in ids and row.get("build_registry_id") == registry

    rows = [row for row in await sessions.list() if in_scope(row)]
    # The normal switch may already have removed the parent's session row.
    # The host supervisor can supply its earlier exact observations for independent readback.
    active = {row.get("sandbox_id") for row in rows}
    if len(active) != len(rows) or any(not in_scope(row) for row in observed):
        raise ValueError("Preview observation does not match the saved pair")
    seen = {}
    for row in [*observed, *rows]:
        key = row.get("sandbox_id")
        identity = tuple(row.get(field) for field in (
            "artifact_id", "app_id", "target_app_id", "user_id", "provider", "session_id",
        ))
        if key in seen and seen[key][0] != identity:
            raise ValueError("Preview session identity changed")
        seen[key] = identity, row
    failed = False
    for _, row in seen.values():
        sandbox = row.get("sandbox_id")
        container = row.get("session_id")
        # Never stop a row with an unverified owner, provider or sandbox identity.
        if (row.get("app_id"), row.get("target_app_id"), row.get("user_id"), row.get("provider")) != (
            host, target, owner, "docker",
        ) or not (
            isinstance(sandbox, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sandbox)
        ):
            failed = True
            continue
        try:
            if sandbox in active:
                await stop(sandbox)
            registration_removed = await registration_absent(sandbox)
            container_removed = isinstance(container, str) and re.fullmatch(r"[0-9a-f]{64}", container) and await container_absent(container)
            failed = failed or not (registration_removed and container_removed)
        except Exception:
            # Continue checking the other verified artifact if this one fails.
            failed = True
    remaining = any(in_scope(row) for row in await sessions.list())
    require(not failed and not remaining)
    return len(seen)


async def cleanup(path, observations=None):
    require(not path.is_symlink() and stat.S_IMODE(path.stat().st_mode) == 0o600)
    pair = json.loads(path.read_text())
    observed = ()
    if observations is not None:
        require(not observations.is_symlink() and stat.S_IMODE(observations.stat().st_mode) == 0o600)
        observed = json.loads(observations.read_text())
        require(isinstance(observed, list) and all(isinstance(row, dict) for row in observed))
    registrar = resolve_keycloak_preview_registrar()
    require(registrar is not None)
    async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
        await registrar._authenticate(client)

        async def registration_absent(sandbox):
            return await registrar._lookup(client, sandbox) is None

        async def container_absent(container):
            found = await asyncio.to_thread(subprocess.check_output, [
                "docker", "ps", "-aq", "--no-trunc", "--filter", f"id={container}",
            ], text=True, timeout=5)
            return not found.strip()

        return await clean_pair(pair, artifacts=get_artifact_store(), sessions=MongoPreviewStore(),
                                stop=get_artifact_preview_sessions().stop,
                                registration_absent=registration_absent, container_absent=container_absent, observed=observed)


if __name__ == "__main__":
    try:
        count = asyncio.run(cleanup(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) == 3 else None))
    except Exception as exc:
        print(json.dumps({"phase": "reading_pair_cleanup", "exact_absence": False, "failure_type": type(exc).__name__}))
        raise SystemExit(1) from None
    print(json.dumps({"phase": "reading_pair_cleanup", "exact_absence": True,
                      "artifacts_checked": 2, "sessions_checked": count}))
