"""Tools that describe parameters as ``Annotated[T, "text"]`` build as AG2 tools.

AG2 builds tool schemas through fast_depends, which evaluates every string in
``Annotated`` metadata as a forward reference. A plain-English description
therefore raised ``SyntaxError`` while the agent was created, before any model
call. The factory now presents those descriptions as pydantic ``Field``
descriptions.
"""

from __future__ import annotations

import importlib.util
import inspect
import sys
import textwrap
from pathlib import Path
from typing import Annotated, Any

import pytest
from ag2 import Agent
from ag2.tools.final.function_tool import FunctionTool
from pydantic import Field

from mozaiksai.core.workflow.agents import factory

BRIEF_TEXT = "Complete owner marketing brief, including product evidence"

TOOL_MODULE = '''
from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any

if TYPE_CHECKING:
    from not_installed_anywhere import Missing


async def capture_brief(
    brief: Annotated[dict[str, Any], "Complete owner marketing brief, including product evidence"],
    context_variables: Annotated[Any, "Runtime context"] = None,
) -> dict[str, Any]:
    return {"brief": brief, "bridge": context_variables}


def count_posts(
    weeks: Annotated[int, "Number of weeks to plan"],
    per_week: Annotated[int, "Posts in each week"] = 2,
) -> int:
    return weeks * per_week


def plain(value: int) -> int:
    return value + 1


def partly_unresolvable(
    note: Annotated[str, "Free text the owner typed"],
    extra: Missing | None = None,
) -> str:
    return note
'''


@pytest.fixture()
def tool_module(tmp_path: Path) -> Any:
    path = tmp_path / "marketing_style_tools.py"
    path.write_text(textwrap.dedent(TOOL_MODULE), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("marketing_style_tools", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


def _schema(fn: Any) -> dict[str, Any]:
    return FunctionTool.ensure_tool(fn).schema.function.parameters


def test_unwrapped_tool_reproduces_the_ag2_failure(tool_module: Any) -> None:
    with pytest.raises(SyntaxError):
        FunctionTool.ensure_tool(tool_module.count_posts)


@pytest.mark.asyncio
async def test_context_tool_builds_with_descriptions_and_receives_bridge(tool_module: Any) -> None:
    bridge = factory.ContextVariablesBridge({"user_id": "owner-1"})
    wrapped = factory._wrap_tool_with_context(tool_module.capture_brief, bridge)

    schema = _schema(wrapped)
    assert list(schema["properties"]) == ["brief"]
    assert schema["properties"]["brief"]["description"] == BRIEF_TEXT
    assert schema["properties"]["brief"]["type"] == "object"
    assert schema["required"] == ["brief"]

    result = await wrapped(brief={"goal": "x"})
    assert result == {"brief": {"goal": "x"}, "bridge": bridge}


def test_context_free_tool_is_wrapped_only_for_descriptions(tool_module: Any) -> None:
    wrapped = factory._wrap_tool_with_context(tool_module.count_posts, object())  # type: ignore[arg-type]

    assert wrapped is not tool_module.count_posts
    assert not inspect.iscoroutinefunction(wrapped)
    schema = _schema(wrapped)
    assert schema["properties"]["weeks"]["description"] == "Number of weeks to plan"
    assert schema["properties"]["per_week"]["description"] == "Posts in each week"
    assert schema["properties"]["per_week"]["default"] == 2
    assert schema["required"] == ["weeks"]
    assert wrapped(4) == 8
    assert wrapped(weeks=4, per_week=3) == 12


def test_tool_without_text_descriptions_is_returned_unchanged(tool_module: Any) -> None:
    assert factory._wrap_tool_with_context(tool_module.plain, object()) is tool_module.plain  # type: ignore[arg-type]


def test_existing_field_metadata_is_kept() -> None:
    def pick(count: Annotated[int, "How many posts", Field(ge=1)]) -> int:
        return count

    wrapped = factory._wrap_tool_with_context(pick, object())  # type: ignore[arg-type]
    prop = _schema(wrapped)["properties"]["count"]
    assert prop["description"] == "How many posts"
    assert prop["minimum"] == 1


def test_declared_signature_wins_over_the_wrapped_function(tool_module: Any) -> None:
    """A decorator's ``__signature__`` is what AG2 validates against; keep it.

    ``functools.wraps`` copies the original ``__annotations__``, which here
    carry no constraint. The runtime's own logging wrapper sits on top.
    """
    from functools import wraps

    from mozaiksai.core.workflow.agents.tools import _wrap_with_validation

    def original(count: Annotated[int, "How many posts"], label: str) -> int:
        return count

    @wraps(original)
    def declared(*args: Any, **kwargs: Any) -> int:
        return original(*args, **kwargs)

    declared.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        [
            inspect.Parameter(
                "count",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=Annotated[int, Field(gt=0, description="Positive count")],
            ),
            inspect.Parameter(
                "label",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=Annotated[str, "Label text"],
            ),
        ],
        return_annotation=int,
    )
    logged = _wrap_with_validation(
        workflow_name="Example",
        agent_name="Agent",
        tool_name="declared",
        func=declared,
        enforce_schema=False,
    )

    wrapped = factory._wrap_tool_with_context(logged, object())  # type: ignore[arg-type]
    properties = _schema(wrapped)["properties"]

    # AG2 builds this schema from the pydantic model that validates each call.
    assert properties["count"]["exclusiveMinimum"] == 0
    assert properties["count"]["description"] == "Positive count"
    assert properties["label"]["description"] == "Label text"
    assert wrapped(3, "x") == 3


def test_one_unresolvable_annotation_does_not_block_the_others(tool_module: Any) -> None:
    fn = tool_module.partly_unresolvable
    sig, changed = factory._llm_tool_signature(fn, inspect.signature(fn))

    assert changed is True
    note = sig.parameters["note"].annotation
    assert note.__metadata__[0].description == "Free text the owner typed"
    # Left exactly as written, as before this change.
    assert sig.parameters["extra"].annotation == "Missing | None"


def test_agent_accepts_the_wrapped_tools(tool_module: Any) -> None:
    tools = tuple(
        factory._wrap_tool_with_context(fn, object())  # type: ignore[arg-type]
        for fn in (tool_module.capture_brief, tool_module.count_posts, tool_module.plain)
    )

    agent = Agent("BriefAgent", prompt="Collect the brief.", tools=tools)

    assert sorted(str(tool.name) for tool in agent.tools) == ["capture_brief", "count_posts", "plain"]
