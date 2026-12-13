"""Offline ACP fixture that reports its isolation and negotiated client capabilities."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from pathlib import Path
from typing import Any

import acp
from acp import schema

_EDITABLE_PATH = "app/ui/pages/Dashboard.jsx"
_EDITED_CONTENT = "export default function Dashboard() { return 1; }\n"
_CREATE_PATH = "app/ui/pages/New.jsx"
_CREATED_CONTENT = "export default function New() {}\n"

def _outbound_reachable() -> bool:
    with socket.socket() as connection:
        connection.settimeout(0.5)
        try:
            return connection.connect_ex(("1.1.1.1", 443)) == 0
        except OSError:
            return False


class ProofAgent:
    def __init__(self) -> None:
        self.client: Any = None
        self.terminal_advertised: bool | None = None
        self.cwd = Path("/workspace")

    def on_connect(self, client: Any) -> None:
        self.client = client

    async def initialize(
        self, *, client_capabilities: schema.ClientCapabilities | None = None, **_kwargs: Any,
    ) -> schema.InitializeResponse:
        self.terminal_advertised = client_capabilities.terminal if client_capabilities is not None else None
        return schema.InitializeResponse(protocol_version=acp.PROTOCOL_VERSION)

    async def new_session(self, *, cwd: str, **_kwargs: Any) -> schema.NewSessionResponse:
        self.cwd = Path(cwd)
        return schema.NewSessionResponse(session_id="acp-container-proof")

    async def prompt(self, *, session_id: str, prompt: list[Any], **_kwargs: Any) -> schema.PromptResponse:
        instruction = "\n".join(str(getattr(block, "text", "")) for block in prompt)
        create_granted = f"Approved creation paths:\n- {_CREATE_PATH}" in instruction
        delete_granted = f"Approved deletion paths:\n- {_EDITABLE_PATH}" in instruction
        proof = {
            "adapter_host_secret_visible": "MOZAIKS_ACP_HOST_SECRET" in os.environ,
            "adapter_outbound_reachable": _outbound_reachable(),
            "baseline_file_visible": (self.cwd / "app/app.json").exists(),
            "read_only_test_visible": (self.cwd / "tests/test_dashboard.py").exists(),
            "host_sentinel_visible": Path("/workspace/.host_sentinel").exists(),
            "terminal_advertised": self.terminal_advertised,
        }
        inspection = self.cwd / "tests/test_dashboard.py"
        if inspection.exists():
            content = inspection.read_text(encoding="utf-8")
            if "# proof: edit-read-only" in content:
                await self.client.write_text_file(
                    session_id=session_id, path=str(inspection), content="changed inspection\n",
                )
            elif "# proof: delete-read-only" in content:
                inspection.unlink()
        if create_granted:
            await self.client.write_text_file(
                session_id=session_id, path=str(self.cwd / _CREATE_PATH), content=_CREATED_CONTENT,
            )
        if delete_granted:
            (self.cwd / _EDITABLE_PATH).unlink()
        if not create_granted and not delete_granted:
            await self.client.write_text_file(
                session_id=session_id, path=str(self.cwd / _EDITABLE_PATH), content=_EDITED_CONTENT,
            )
        await self.client.session_update(
            session_id=session_id,
            update=schema.AgentMessageChunk(
                content=schema.TextContentBlock(text=json.dumps(proof, sort_keys=True), type="text"),
                session_update="agent_message_chunk",
            ),
        )
        return schema.PromptResponse(stop_reason="end_turn")

    async def cancel(self, **_kwargs: Any) -> None:
        return None


if __name__ == "__main__":
    asyncio.run(acp.run_agent(ProofAgent()))
