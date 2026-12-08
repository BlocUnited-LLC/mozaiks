"""Prepare and verify the disposable Studio carrier's synthetic Luna profiles."""
from copy import deepcopy

from bounded_launcher import BoundedChatProfile, _check_route

PROFILE = BoundedChatProfile("gpt-6-luna", "http://fixture-gateway:8765/v1", 4096, "none")


def transport_options():
    return {
        "api_type": "openai",
        "model": PROFILE.model,
        "base_url": PROFILE.base_url,
        "use_responses_api": False,
        "reasoning_effort": "none",
        "max_completion_tokens": PROFILE.output_tokens,
        "max_retries": 0,
    }


def build_document(synthetic_key):
    return {"providers": [{**transport_options(), "api_key": synthetic_key}]}


def refinement_overlay(raw):
    result = deepcopy(raw)
    for lane in ("scope", "coding"):
        profile = result["llm_profiles"][result[lane]["llm_profile"]]
        profile["llm_config"] = {**transport_options(), "retry_count": 0,
                                 "schema_validation_retries": 0}
    return result


async def assert_runtime_profiles(config):
    """Call in the Studio carrier after fixtures have been applied."""
    from mozaiksai.core.workflow.llm_config import resolve_workflow_model

    for selection in ("openai", f"openai:{PROFILE.model}"):
        build = await resolve_workflow_model(selection)
        if build is None:
            raise ValueError("build: selected model is missing")
        _check_route(PROFILE, "build", build)
    for selection in ("google", "openai:unapproved"):
        if await resolve_workflow_model(selection) is not None:
            raise ValueError("build: unauthorized model was accepted")
    saved = config.for_refinement_model("openai")
    for lane in ("scope", "coding"):
        _check_route(PROFILE, lane, saved.resolve_capability_llm_config(lane))
