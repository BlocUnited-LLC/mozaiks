"""Launcher-only, in-process qualification of server-owned Factory dispatch."""
from contextvars import ContextVar
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import JSONResponse

from luna_reservation import _digest, _standard_chat
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.usage.context import AuxiliaryUsageContext
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from reading_list_transcript import ReadingListTranscriptGateway, STAGES


@dataclass(frozen=True)
class Worker:
    kind: str
    workflow: str
    agent: str
    app: str
    user: str
    chat: str
    build: str
    target: str


def worker_from_usage(usage):
    """Use the same typed metadata as existing server-owned usage accounting."""
    values = usage._context_variables
    workflow = usage._workflow_name
    if usage._execution_kind == "workflow":
        if not isinstance(values, ContextVariablesBridge):
            raise ValueError("Workflow requires a bound server bridge")
        data = values.snapshot()
        if values._run_identity != (workflow, data.get("app_id"), data.get("chat_id")):
            raise ValueError("Workflow session identity mismatch")
    elif usage._execution_kind == "auxiliary":
        data = AuxiliaryUsageContext.model_validate(values).model_dump(mode="python")
        if data.get("workflow_name") != workflow:
            raise ValueError("Auxiliary workflow identity mismatch")
    else:
        raise ValueError("Unknown dispatch kind")
    binding = RunBuildBinding.model_validate(data.get("run_build_binding"))
    app, user, chat = (data.get(key) for key in ("app_id", "user_id", "chat_id"))
    if not all(isinstance(part, str) and part for part in (workflow, usage._agent_name, app, user, chat)):
        raise ValueError("Missing bounded dispatch identity")
    return Worker(usage._execution_kind, workflow, usage._agent_name, app, user, chat,
                  binding.build_id, binding.target_app_id)


@dataclass
class _Permit:
    gateway: object
    scope: Worker
    used: bool = False
    active: bool = True


_permit = ContextVar("reading_qualification_permit", default=None)


class TrustedReadingGateway(ReadingListTranscriptGateway):
    """The transport cannot create a stage or turn from an HTTP request."""

    def __init__(self, *, workers, edit_digests, **kwargs):
        super().__init__(**kwargs)
        route_stages = (*STAGES, "scope", "coding")
        if tuple(workers) != route_stages or set(edit_digests) - {"scope", "coding"}:
            raise ValueError("An exact bounded dispatch plan is required")
        self._workers = dict(workers)
        self._edit_digests = dict(edit_digests)
        self._cursor = -1
        self._selected = None
        self._stage_floor = 0
        self._dispatch_ids = set()
        self._active = False

    def arm(self, stage, *, dispatch_id):
        """Called by launcher control code after an authoritative workflow transition."""
        plan = tuple(self._workers)
        if self._active or self._cursor + 1 >= len(plan) or plan[self._cursor + 1] != stage:
            raise ValueError("Invalid bounded stage transition")
        if not isinstance(dispatch_id, str) or not dispatch_id or dispatch_id in self._dispatch_ids:
            raise ValueError("Replayed bounded dispatch")
        if self._selected is not None and self.attempts - self._stage_floor != self._stage_limit():
            raise ValueError("Preceding bounded stage is incomplete")
        if stage not in STAGES and stage not in self._edit_digests:
            raise ValueError("Unqualified edit dispatch")
        if stage in STAGES:
            super().start_stage(stage)
        self._cursor += 1
        self._selected = stage
        self._stage_floor = self.attempts
        self._dispatch_ids.add(dispatch_id)

    def _stage_limit(self):
        return 2 if self._selected == "app_review" else 1

    async def run_bound(self, usage, invoke):
        worker = worker_from_usage(usage)
        if (self._active or self._selected is None or worker != self._workers[self._selected]
                or self.attempts - self._stage_floor >= self._stage_limit()):
            raise ValueError("Unqualified or exhausted Factory dispatch")
        permit = _Permit(self, worker)
        token = _permit.set(permit)
        self._active = True
        try:
            return await invoke()
        finally:
            self._active = False
            permit.active = False
            _permit.reset(token)

    async def dispatch(self, request: Request):
        permit = _permit.get()
        if (permit is None or permit.gateway is not self or not permit.active or permit.used
                or permit.scope != self._workers.get(self._selected)):
            return JSONResponse({"error": "No active bounded Factory dispatch"}, status_code=403)
        permit.used = True
        return await super().dispatch(request)

    def validate_request(self, request):
        if self._selected in self._edit_digests:
            return (_standard_chat(request)
                    and _digest(request.get("response_format")) == self._edit_digests[self._selected])
        return super().validate_request(request)
