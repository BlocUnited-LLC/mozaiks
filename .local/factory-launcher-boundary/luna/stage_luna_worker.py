"""Stage the already-tested worker integration without a pytest dependency."""
import ast
from pathlib import Path
import sys

source = Path(sys.argv[1]).read_text()
tree = ast.parse(source)
worker = next(node for node in tree.body
              if isinstance(node, ast.AsyncFunctionDef) and node.name == "test_real_ag2_and_appreview_share_journal")
head = source[:source.index("@pytest.mark.asyncio")].replace("import pytest\n", "")
body = ast.get_source_segment(source, worker).replace(
    "async def test_real_ag2_and_appreview_share_journal(tmp_path, monkeypatch):",
    "async def run_worker(tmp_path):",
).replace(
    '    monkeypatch.setenv("LLM_PRIMARY_API_TYPE", "openai")\n'
    '    monkeypatch.setenv("LLM_PRIMARY_API_KEY", "synthetic-gateway")\n', "",
).replace(
    '    print("shared journal: build 1, task correction 3, AppReview 2, edits 2, denied 3, forwarded 8")',
    "",
).replace('ENDPOINT = "http://capture-only.invalid/v1"', 'ENDPOINT = "http://fixture-gateway:8765/v1"')
# The running Studio owns the operator-selected catalog and its synthetic key.
head = head.replace('http://capture-only.invalid/v1', 'http://fixture-gateway:8765/v1')
tail = '''
if __name__ == "__main__":
    import asyncio
    import tempfile
    from mozaiksai.core.workflow.llm_config import resolve_workflow_model

    async def main():
        for name in ("openai", "openai:gpt-6-luna"):
            provider = await resolve_workflow_model(name)
            assert provider and provider["base_url"] == ENDPOINT
            assert provider["max_completion_tokens"] == OUTPUT and provider["max_retries"] == 0
        for name in ("google", "openai:unapproved"):
            assert await resolve_workflow_model(name) is None
        with tempfile.TemporaryDirectory(prefix="luna-joined-") as scratch:
            await run_worker(Path(scratch))
        print(json.dumps({"phase":"joined_luna_runtime","holds":8,"forwards":8,"denied":3,
                          "saved_selector":True,"explicit_selector":True}))

    asyncio.run(asyncio.wait_for(main(), 40))
'''
head = head.replace('meter = load_meter()', 'os.environ["LUNA_METER_FIXTURE"] = sys.argv[1]\nmeter = load_meter()')
body = body.replace('api_key="synthetic-gateway"', 'api_key=os.environ["LLM_PRIMARY_API_KEY"]')
body = body.replace('sdk, ENDPOINT, "synthetic-gateway", OUTPUT',
                    'sdk, ENDPOINT, os.environ["LLM_PRIMARY_API_KEY"], OUTPUT')
head = head.replace('"Bearer synthetic-gateway"', '"Bearer " + os.environ["LLM_PRIMARY_API_KEY"]')
head = head.replace('token="synthetic-gateway"', 'token=os.environ["LLM_PRIMARY_API_KEY"]')
head = head.replace('from luna_chat_capture import declared_tool, load_yaml',
'''from functools import wraps
import inspect
from capture_routes import signature_only, load_yaml


def declared_tool(spec):
    signature = signature_only("AppReview", spec)

    @wraps(signature)
    async def inert(*args, **kwargs):
        return {"fixture": True}

    inert.__signature__ = inspect.signature(signature)
    return inert''')
Path(sys.argv[2]).write_text(head + body + "\n" + tail)
