"""Local wiring for the existing isolated Studio model-profile carrier."""
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from unittest.mock import patch

import httpx
from ag2.middleware.base import Middleware

from mozaiksai.core import observability
from mozaiksai.core.adapters import ag2_agent_runner
from mozaiksai.core.usage.middleware import MozaiksUsageMiddleware
from mozaiksai.core.workflow.agents import factory
from relay_qualification import MODEL, OUTPUT, make_packet, read_frame, write_frame
from trusted_dispatch import Worker, worker_from_usage


class RelayRefusal(ValueError):
    pass


PRE_REVISION_SCHEMAS = {
    "ChangeClassifier": "ChangeClassifierResult",
    "DependencyGraphAgent": "DependencyGraphAssessment",
    "ScopeProposer": "ScopeProposal",
}


@dataclass
class PreRevisionPermit:
    worker: Worker
    source_id: str
    dispatch_id: str
    used: bool = False

    def authorize(self, usage):
        data = usage._context_variables
        if (self.used or usage._execution_kind != "auxiliary"
                or usage._agent_name != self.worker.agent or self.worker.agent not in PRE_REVISION_SCHEMAS
                or data.get("run_build_binding") is not None
                or (data.get("app_id"), data.get("user_id")) != (self.worker.app, self.worker.user)):
            raise RelayRefusal("unapproved_pre_revision_dispatch")
        return self.worker


INLINE_SCHEMAS = {"DependencyGraphAgent": "DependencyGraphAssessment", "CodingWorker": "StructuredCodingEdits"}


@dataclass
class InlinePermit:
    worker: Worker
    binding: dict
    source_id: str
    dispatch_id: str
    used: bool = False

    def authorize(self, usage):
        data = usage._context_variables
        if (self.used or usage._execution_kind != "auxiliary"
                or usage._agent_name != self.worker.agent or self.worker.agent not in INLINE_SCHEMAS
                or data.get("chat_id") is not None or data.get("run_build_binding") != self.binding
                or (data.get("app_id"), data.get("user_id")) != (self.worker.app, self.worker.user)):
            raise RelayRefusal("unapproved_inline_dispatch")
        return self.worker


inline_permits = ContextVar("inline_permits", default=None)
pre_revision_permit = ContextVar("pre_revision_permit", default=None)


@contextmanager
def install_relay(connection, *, campaign, endpoint, client, receipt, combine_design_fixture_turn=False):
    """Install before the local Studio runner constructs any model worker."""
    worker_context = ContextVar("isolated_studio_relay_worker", default=None)
    sequence = 0

    class RelayUsage(MozaiksUsageMiddleware):
        async def on_llm_call(self, call_next, events, context):
            permits = inline_permits.get() or pre_revision_permit.get() or {}
            stage = permits.get(self._agent_name)
            worker = stage.authorize(self) if stage is not None else worker_from_usage(self)
            token = worker_context.set(worker)
            try:
                return await call_next(events, context)
            finally:
                worker_context.reset(token)

    async def forward(request):
        nonlocal sequence
        owner = worker_context.get()
        if owner is None or str(request.url) != endpoint + "/chat/completions":
            raise RelayRefusal("unbound_or_unapproved_model_destination")
        body = json.loads(request.content)
        wire = request.content
        messages = body.get("messages", [])
        schema = body.get("response_format", {}).get("json_schema", {}).get("name")
        if (combine_design_fixture_turn
                and (owner.workflow, owner.agent, schema) == ("DesignDocs", "DesignDocsAgent", "DesignDocsBundle")
                and [m.get("role") for m in messages] == ["system", "user", "user"]
                and all(set(m) == {"role", "content"} and isinstance(m["content"], str) for m in messages)):
            body["messages"] = [messages[0], {
                "role": "user", "content": messages[1]["content"] + "\n\n" + messages[2]["content"],
            }]
            wire = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
        inline = inline_permits.get()
        if inline and owner.agent in INLINE_SCHEMAS:
            stage = inline.get(owner.agent)
            coding = inline.get("CodingWorker")
            if (stage is None or stage.used or owner != stage.worker or schema != INLINE_SCHEMAS[owner.agent]
                    or (owner.agent == "DependencyGraphAgent" and coding.used)):
                raise RelayRefusal("unapproved_inline_dispatch")
            stage.used = True
        permit = pre_revision_permit.get()
        if not inline and owner.agent in PRE_REVISION_SCHEMAS and owner.workflow == "AppReview":
            stage = permit.get(owner.agent) if permit else None
            if stage is None or stage.used or owner != stage.worker or schema != PRE_REVISION_SCHEMAS[owner.agent]:
                raise RelayRefusal("unapproved_classifier_request")
            scope = permit.get("ScopeProposer")
            if owner.agent == "DependencyGraphAgent" and scope is not None and scope.used:
                raise RelayRefusal("dependency_graph_after_scope")
            stage.used = True
        sequence += 1
        write_frame(connection, make_packet(campaign, sequence, asdict(owner), wire))
        response = read_frame(connection)
        receipt.append({
            "workflow": owner.workflow, "agent": owner.agent, "status": response["status"],
            "schema": body.get("response_format", {}).get("json_schema", {}).get("name"),
            "functions": tuple(tool.get("function", {}).get("name") for tool in body.get("tools", [])),
            "reason": response.get("reason"),
        })
        if response["status"] != 200:
            reason = response.get("reason")
            if isinstance(reason, dict):
                reason = reason["code"]
            raise RelayRefusal(reason or "request_outside_admitted_envelope")
        return httpx.Response(200, json=response["body"])

    def bind_factory(original):
        def construct(*args, config, **kwargs):
            if config.model != MODEL or config.max_completion_tokens != OUTPUT or config.max_retries != 0:
                raise RelayRefusal("unapproved_model_profile")
            if config.base_url != endpoint or config.streaming or config.reasoning_effort != "none":
                raise RelayRefusal("unapproved_transport")
            return original(*args, config=config.copy(http_client=client), **kwargs)
        return construct

    def build_usage(**kwargs):
        return Middleware(RelayUsage, **kwargs)

    with (
        patch.object(factory, "Agent", bind_factory(factory.Agent)),
        patch.object(ag2_agent_runner, "Agent", bind_factory(ag2_agent_runner.Agent)),
        patch.object(observability, "build_ag2_usage_middleware", side_effect=build_usage),
        patch.object(ag2_agent_runner, "build_ag2_usage_middleware", side_effect=build_usage),
    ):
        yield httpx.MockTransport(forward)
