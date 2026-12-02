"""Bounded native AG2 Network + existing journey owners + real isolated Mongo proof.

Synthetic trusted workflow contracts are source-authored in the test fixture.
The transport below substitutes socket delivery only. It dispatches the existing
AG2NetworkRunner directly, so this is not a full host/worker/UI acceptance test.
Start is seeded and completed deterministically; A, B and C each make one live
model call. No generated tool code is executed. Example (isolated Mongo required):

  python scripts/smoke_journey_fanin_live.py --allow-live-llm --env-file .env \
    --mongo-uri mongodb://127.0.0.1:27193 --evidence-dir .tmp/fanin-acceptance
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import importlib.metadata
import json
import os
import sys
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--allow-live-llm', action='store_true', help='Explicitly authorize at most four live model transmissions')
parser.add_argument('--env-file', type=Path, help='Read only the OpenAI key and optional provider endpoint into this process')
parser.add_argument('--mongo-uri', required=True, help='Isolated local Mongo instance for synthetic acceptance records')
parser.add_argument('--evidence-dir', required=True, type=Path)
parser.add_argument('--model', default='gpt-4o-mini')
args = parser.parse_args()
if not args.allow_live_llm:
    parser.error('--allow-live-llm is required')
if args.evidence_dir.exists():
    parser.error('Use a fresh evidence directory to preserve prior attempts')
EVIDENCE = args.evidence_dir.resolve()
EVIDENCE.mkdir(parents=True)
sys.path.insert(0, str(ROOT))
from dotenv import dotenv_values

settings = dotenv_values(args.env_file) if args.env_file else {}
for key in ('OPENAI_API_KEY', 'LLM_PRIMARY_BASE_URL'):
    if settings.get(key):
        os.environ[key] = settings[key]
MODEL = args.model
SECRETS = [os.environ['OPENAI_API_KEY']]
del settings
os.environ.update(MONGO_URI=args.mongo_uri,
    LOGS_BASE_DIR=str(EVIDENCE/'logs'), LOG_LEVEL='WARNING',
    USAGE_EVENTS_ENABLED='false', AG2_OTEL_ENABLED='false', OTEL_SDK_DISABLED='true',
    RUNTIME_PLATFORM_EXTENSIONS='', MOZAIKS_LAUNCH_CONTEXT_PROVIDER='',
    MOZAIKS_AGENT_TRANSCRIPT_LOGGING_ENABLED='false')

state = {'run_id': EVIDENCE.name, 'ag2': importlib.metadata.version('ag2'), 'model': MODEL,
         'max_physical_calls': 4, 'wall_limit_seconds': 180, 'transmissions': [], 'usage': [], 'runs': [],
         'scope': 'Start seeded completed; A/B/C live native AG2 Network + real isolated Mongo + existing SessionRouter/JourneyOrchestrator; socket-only harness, not full host/worker/UI'}

def save():
    value = json.dumps(state, indent=2, default=str)
    for secret in SECRETS:
        value = value.replace(secret, '[REDACTED]')
    (EVIDENCE/'execution.json').write_text(value, encoding='utf-8')

import httpx2

original_send = httpx2.AsyncClient.send
async def bounded_send(self, request, *args, **kwargs):
    if len(state['transmissions']) >= 4:
        raise RuntimeError('Physical call bound exhausted')
    row = {'ordinal': len(state['transmissions'])+1, 'host': request.url.host, 'started_at': time.time()}
    state['transmissions'].append(row)
    try:
        response = await original_send(self, request, *args, **kwargs)
        row['status'] = response.status_code
        return response
    finally:
        row['finished_at'] = time.time()
        save()
httpx2.AsyncClient.send = bounded_send

from ag2 import Agent
from ag2.events import UsageEvent
from ag2.stream import MemoryStream

original_stream_send = MemoryStream.send
async def usage_send(self, event, context):
    if isinstance(event, UsageEvent) and not any(row['event_id'] == event.event_id for row in state['usage']):
        state['usage'].append({'event_id': event.event_id, 'model': event.model,
                               'usage': dataclasses.asdict(event.usage)})
        save()
    return await original_stream_send(self, event, context)
MemoryStream.send = usage_send

from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, ConfigDict

from mozaiksai.core.adapters.ag2_knowledge_store import MongoAG2KnowledgeStore
from mozaiksai.core.adapters.ag2_network_runner import AG2NetworkRunner, AG2NetworkRunnerRequest
from mozaiksai.core.adapters.llm_fallback import llm_config_to_ag2_config
from mozaiksai.core.data.persistence.persistence_manager import AG2PersistenceManager
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.runtime.composition.platform_hooks import PlatformHookRegistry
from mozaiksai.core.session import router as router_module
from mozaiksai.core.session.persistence import SessionStateStore
from mozaiksai.core.session.router import SessionRouter
from mozaiksai.core.workflow.context.authority import build_context_authority_policy
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.context.variables import _load_context_async
from mozaiksai.core.workflow.pack import journey_orchestrator as journey_module
from mozaiksai.core.workflow.workflow_manager import workflow_manager
from tests.test_workflow_inputs import fixture


class Reply(BaseModel):
    model_config = ConfigDict(extra='forbid')
    value: str

async def main():
    run_id = uuid4().hex[:10]
    client = AsyncIOMotorClient(os.environ['MONGO_URI'], tz_aware=True, serverSelectionTimeoutMS=5000)
    db = client[f'mozaiks_fanin_{run_id}']
    await client.admin.command('ping')
    state.update(database=db.name, app_id=f'fanin-{run_id}', user_id='synthetic-owner')
    _, pack, configs, _, _ = fixture()
    for config in configs.values():
        config['transition_graph'] = {'transition_rules': [{'source_agent': 'Worker', 'target_agent': 'terminate', 'transition_type': 'after_turn'}]}
    workflow_manager.get_config = lambda name: configs.get(name)
    workflow_manager.resolve_workflow_path = lambda _: None
    router_module.load_global_pack_graph = lambda: pack
    journey_module.load_global_pack_graph = lambda: pack
    PlatformHookRegistry._instance = PlatformHookRegistry()

    class Persistence(AG2PersistenceManager):
        async def _coll(self, name=None):
            return db[name or 'ChatSessions']

    pm = Persistence()
    store = SessionStateStore(pm)
    router = SessionRouter(persistence=pm, store=store)
    orchestrator = journey_module.JourneyOrchestrator()
    both_started = asyncio.Event()
    producer_starts = 0

    class Transport:
        def __init__(self):
            self.connections = {}
            self._background_tasks = {}
            self.events = []
        def _get_or_create_persistence_manager(self):
            return pm
        async def send_event_to_ui(self, event, chat_id):
            self.events.append({'chat_id': chat_id, 'event': event})
        async def _run_workflow_background(self, *, chat_id, workflow_name, **kwargs):
            nonlocal producer_starts
            row = {'workflow': workflow_name, 'chat_id': chat_id, 'started_at': time.time()}
            state['runs'].append(row)
            try:
                persisted = await pm.fetch_chat_session_extra_context(chat_id=chat_id, app_id=state['app_id'],
                    workflow_name=workflow_name, user_id=state['user_id'])
                context = await _load_context_async(workflow_name, state['app_id'],
                    runtime_context={'app_id': state['app_id'], 'chat_id': chat_id, 'user_id': state['user_id'], 'workflow_name': workflow_name},
                    persisted_context=persisted)
                if workflow_name in ('A', 'B'):
                    producer_starts += 1
                    if producer_starts == 2:
                        both_started.set()
                    await asyncio.wait_for(both_started.wait(), timeout=10)
                    expected = f'{workflow_name}_{run_id}'
                    prompt = f'Return exactly the JSON object with value equal to {expected!r}. This is synthetic acceptance data.'
                else:
                    a, b = detach(context.get('a_result')), detach(context.get('b_result'))
                    row['received_projections'] = {'a': a, 'b': b}
                    row['snapshot'] = detach(context.get('workflow_inputs'))
                    assert a == {'value': f'A_{run_id}'} and b == {'value': f'B_{run_id}'}, row
                    expected = f'A_{run_id}|B_{run_id}'
                    prompt = ('Read both admitted producer objects below. Return JSON with value equal to a.value + "|" + b.value. '
                              + json.dumps({'a': a, 'b': b}))
                model_config = llm_config_to_ag2_config({'config_list': [{'api_type': 'openai', 'model': MODEL,
                    'api_key': os.environ['OPENAI_API_KEY'], 'base_url': os.environ.get('LLM_PRIMARY_BASE_URL')}],
                    'streaming': False, 'temperature': 0, 'max_tokens': 128, 'max_retries': 0, 'timeout': 45})
                agent = Agent('Worker', prompt=prompt, config=model_config, response_schema=Reply)
                policy = build_context_authority_policy(workflow_name=workflow_name,
                    definitions=configs[workflow_name]['context_variables']['definitions'],
                    transition_rules=configs[workflow_name]['transition_graph']['transition_rules'])
                knowledge = MongoAG2KnowledgeStore(app_id=state['app_id'], chat_id=chat_id,
                    collection=db.AG2Heads, chunks_collection=db.AG2Chunks)
                result = await AG2NetworkRunner().run(AG2NetworkRunnerRequest(workflow_name=workflow_name,
                    chat_id=chat_id, app_id=state['app_id'], agents={'Worker': agent}, initial_agent_name='Worker',
                    initial_message='Run the synthetic acceptance task.', transition_rules=configs[workflow_name]['transition_graph']['transition_rules'],
                    structured_registry={'Worker': Reply}, context_variables=context.to_dict(), context_authority_policy=policy,
                    max_turns=3, idle_timeout_seconds=60, knowledge_store=knowledge))
                row.update(status=result.status.value, error=result.error, outputs=result.structured_outputs,
                           channel_id=result.channel_id, finished_at=time.time())
                assert result.status is RunStatus.COMPLETED, row
                output = result.structured_outputs[-1]['structured_data']
                assert output == {'value': expected}, output
                if workflow_name in ('A', 'B'):
                    await pm.persist_context_variables(chat_id=chat_id, app_id=state['app_id'], workflow_name=workflow_name,
                                                        variables={'result': output})
                await pm.mark_chat_completed(chat_id, app_id=state['app_id'])
                await orchestrator.handle_run_complete({'chat_id': chat_id, 'workflow_name': workflow_name,
                    'app_id': state['app_id'], 'user_id': state['user_id'], 'status': 1, 'run_completed': True})
            except BaseException as error:
                row.update(error=repr(error), failed=True, finished_at=time.time())
                raise
            finally:
                save()

    transport = Transport()
    async def get_conn(chat_id):
        return transport.connections.get(chat_id), transport
    async def get_router(**kwargs):
        return router
    orchestrator._get_transport_conn = get_conn
    journey_module.get_session_router_for_chat = get_router
    start_chat = f'start-{run_id}'
    await pm.create_chat_session(start_chat, state['app_id'], 'Start', state['user_id'])
    await router.bind_workflow_session(app_id=state['app_id'], user_id=state['user_id'], workflow_id='Start',
                                       chat_id=start_chat, journey_id='review', journey_position=0)
    await pm.mark_chat_completed(start_chat, app_id=state['app_id'])
    transport.connections[start_chat] = {'websocket': object(), 'ws_id': 9876, 'workflow_name': 'Start',
                                        'app_id': state['app_id'], 'user_id': state['user_id']}
    await orchestrator.handle_run_complete({'chat_id': start_chat, 'workflow_name': 'Start', 'app_id': state['app_id'],
                                            'user_id': state['user_id'], 'status': 1, 'run_completed': True})
    while transport._background_tasks and any(not task.done() for task in transport._background_tasks.values()):
        await asyncio.gather(*list(transport._background_tasks.values()))
    for task in transport._background_tasks.values():
        task.result()
    sessions = await pm._coll()
    children = await sessions.find({'workflow_name': 'C'}).to_list(length=3)
    assert len(children) == 1, children
    producer_docs = await sessions.find({'workflow_name': {'$in': ['A', 'B']}}).to_list(length=3)
    await asyncio.gather(*[orchestrator.handle_run_complete({'chat_id': doc['_id'], 'workflow_name': doc['workflow_name'],
        'app_id': state['app_id'], 'user_id': state['user_id'], 'status': 1, 'run_completed': True}) for repeat in range(2) for doc in producer_docs])
    assert await sessions.count_documents({'workflow_name': 'C'}) == 1
    a, b = state['runs'][:2]
    state['producers_overlap'] = max(a['started_at'], b['started_at']) < min(a['finished_at'], b['finished_at'])
    assert state['producers_overlap']
    state['session_count'] = await sessions.count_documents({})
    state['consumer_count_after_duplicate_completions'] = 1
    state['final_cursor'] = dataclasses.asdict(await store.load(app_id=state['app_id'], user_id=state['user_id']))
    assert state['final_cursor']['journey_position'] == 2
    state['result'] = 'passed'
    save()
    client.close()

if __name__ == '__main__':
    try:
        asyncio.run(asyncio.wait_for(main(), timeout=180))
    except BaseException as error:
        state.update(result='failed', error=repr(error))
        save()
        raise
    finally:
        matches = []
        for path in EVIDENCE.rglob('*'):
            if path.is_file():
                data = path.read_bytes()
                for secret in SECRETS:
                    if secret.encode() in data:
                        matches.append(str(path.relative_to(EVIDENCE)))
                    data = data.replace(secret.encode(), b'[REDACTED]')
                if data != path.read_bytes():
                    path.write_bytes(data)
        save()
        (EVIDENCE/'credential-scan.json').write_text(json.dumps({
            'credential_values_found_before_redaction': bool(matches), 'redacted_files': matches,
            'credential_values_found_after_redaction': any(
                secret.encode() in path.read_bytes() for secret in SECRETS
                for path in EVIDENCE.rglob('*') if path.is_file()),
        }, indent=2), encoding='utf-8')
