"""Capture only the exact disposable preview identities before the UI switches."""

import asyncio
import json
import os
import re
import sys
from pathlib import Path

from portable_pair import require

from mozaiksai.core.sandbox.preview_sessions import MongoPreviewStore


async def observe(root, member):
    require(member in {"parent", "child"})
    pair = json.loads((root / "reading-artifact-pair.json").read_text())
    artifact = pair[member]["id"]
    rows = [row for row in await MongoPreviewStore().list() if row.get("artifact_id") == artifact
            and row.get("build_registry_id") == pair["registry"]]
    require(len(rows) == 1)
    row, = rows
    require((row.get("app_id"), row.get("target_app_id"), row.get("user_id"), row.get("provider"))
            == (pair["host"], pair["target"], pair["owner"], "docker"))
    require(isinstance(row.get("session_id"), str) and re.fullmatch(r"[0-9a-f]{64}", row["session_id"]))
    path = root / "observed-previews.json"
    prior = json.loads(path.read_text()) if path.exists() else []
    require(not any(item["artifact_id"] == artifact for item in prior))
    fields = ("artifact_id", "build_registry_id", "app_id", "target_app_id", "user_id",
              "provider", "sandbox_id", "session_id")
    pending = path.with_suffix(".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(pending, flags, 0o600), "w") as stream:
        json.dump([*prior, {key: row[key] for key in fields}], stream)
    pending.replace(path)


if __name__ == "__main__":
    try:
        asyncio.run(observe(Path(sys.argv[1]), sys.argv[2]))
    except Exception as exc:
        print(json.dumps({"phase": "preview_observation", "ok": False, "failure_type": type(exc).__name__}))
        raise SystemExit(1) from None
