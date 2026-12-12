from __future__ import annotations

from types import SimpleNamespace

import pytest
from ag2 import MemoryStream
from ag2.events import HumanInputRequest, ToolCallsEvent

from mozaiksai.core.adapters.ag2_stream_storage import MongoAG2StreamStorage, stream_id_for_run


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, key, direction):
        reverse = int(direction or 1) < 0
        self._docs.sort(key=lambda item: item.get(key, 0), reverse=reverse)
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    async def to_list(self, length=None):
        if length is None:
            return list(self._docs)
        return list(self._docs)[:length]


class _FakeEventsCollection:
    def __init__(self) -> None:
        self.docs: list[dict] = []
        self.index_calls: list[tuple] = []

    async def create_index(self, keys, **kwargs):
        self.index_calls.append((keys, kwargs))
        return None

    async def insert_one(self, doc):
        self.docs.append(dict(doc))

    async def insert_many(self, docs):
        for doc in docs:
            self.docs.append(dict(doc))

    def find(self, query, projection=None):
        matched = []
        for doc in self.docs:
            include = True
            for key, value in query.items():
                if doc.get(key) != value:
                    include = False
                    break
            if include:
                matched.append(dict(doc))
        return _FakeCursor(matched)

    async def delete_many(self, query):
        kept = []
        for doc in self.docs:
            if all(doc.get(key) == value for key, value in query.items()):
                continue
            kept.append(doc)
        self.docs = kept


class _FakeHeadsCollection:
    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}
        self.find_one_and_update_calls: list[tuple] = []

    @staticmethod
    def _assert_no_operator_conflicts(update):
        update = update or {}
        operator_keys = {
            name: set((update.get(name) or {}).keys())
            for name in ("$inc", "$set", "$setOnInsert")
        }
        conflicts: set[str] = set()
        names = list(operator_keys)
        for index, left_name in enumerate(names):
            for right_name in names[index + 1:]:
                conflicts.update(operator_keys[left_name] & operator_keys[right_name])
        if conflicts:
            raise AssertionError(f"conflicting Mongo update operators for keys: {sorted(conflicts)}")

    async def create_index(self, keys, **kwargs):
        return None

    async def find_one_and_update(self, query, update, upsert=False, return_document=None):
        self._assert_no_operator_conflicts(update)
        self.find_one_and_update_calls.append((dict(query), update, upsert, return_document))
        stream_id = str(query.get("stream_id"))
        current = dict(self.docs.get(stream_id) or {})
        if not current and upsert:
            current.update((update or {}).get("$setOnInsert") or {})
            current.update({"stream_id": stream_id})
        for key, value in ((update or {}).get("$set") or {}).items():
            current[key] = value
        for key, value in ((update or {}).get("$inc") or {}).items():
            current[key] = int(current.get(key, 0) or 0) + int(value)
        self.docs[stream_id] = current
        return dict(current)

    async def update_one(self, query, update, upsert=False):
        self._assert_no_operator_conflicts(update)
        stream_id = str(query.get("stream_id"))
        current = dict(self.docs.get(stream_id) or {})
        if not current and upsert:
            current.update((update or {}).get("$setOnInsert") or {})
            current.update({"stream_id": stream_id})
        for key, value in ((update or {}).get("$set") or {}).items():
            current[key] = value
        self.docs[stream_id] = current

    async def delete_one(self, query):
        self.docs.pop(str(query.get("stream_id")), None)


@pytest.mark.asyncio
async def test_ag2_stream_storage_round_trips_history_through_memory_stream() -> None:
    events = _FakeEventsCollection()
    heads = _FakeHeadsCollection()
    storage = MongoAG2StreamStorage(app_id="app_1", events_collection=events, heads_collection=heads)
    stream = MemoryStream(storage=storage, id=stream_id_for_run("app_1", "chat_1"))

    original_events = [HumanInputRequest("Need more input"), ToolCallsEvent()]
    await storage.set_history(stream.id, original_events)

    restored_events = list(await stream.history.get_events())

    assert [type(event).__name__ for event in restored_events] == ["HumanInputRequest", "ToolCallsEvent"]
    assert restored_events[0].content == "Need more input"


@pytest.mark.asyncio
async def test_anthropic_replay_blocks_survive_mongo_history_round_trip() -> None:
    pytest.importorskip("anthropic")
    from ag2.config.anthropic.events import AnthropicModelResponse
    from ag2.events import ModelMessage, ModelResponse
    from anthropic.types import TextBlock, ThinkingBlock

    storage = MongoAG2StreamStorage(app_id="app", events_collection=_FakeEventsCollection(),
                                    heads_collection=_FakeHeadsCollection())
    stream_id = stream_id_for_run("app", "chat")
    blocks = [ThinkingBlock(type="thinking", thinking="fixture", signature="fixture-signature"),
              TextBlock(type="text", text="Ready")]
    await storage.set_history(stream_id, [
        ModelResponse(ModelMessage("Previous")),
        AnthropicModelResponse(ModelMessage("Ready"), replay_blocks=blocks),
    ])
    previous, current = await storage.get_history(stream_id)
    assert type(previous) is ModelResponse and previous.content == "Previous"
    assert isinstance(current, AnthropicModelResponse)
    assert current.blocks_for_replay() == blocks


@pytest.mark.asyncio
async def test_ag2_stream_storage_save_event_appends_sequences() -> None:
    events = _FakeEventsCollection()
    heads = _FakeHeadsCollection()
    storage = MongoAG2StreamStorage(app_id="app_1", events_collection=events, heads_collection=heads)
    stream = MemoryStream(storage=storage, id=stream_id_for_run("app_1", "chat_2"))
    context = SimpleNamespace(stream=stream)

    await storage.save_event(HumanInputRequest("one"), context)
    await storage.save_event(HumanInputRequest("two"), context)

    restored_events = list(await storage.get_history(stream.id))

    assert [event.content for event in restored_events] == ["one", "two"]
    assert [doc["sequence"] for doc in events.docs] == [1, 2]


@pytest.mark.asyncio
async def test_ag2_stream_storage_next_sequence_only_updates_counter_with_inc() -> None:
    events = _FakeEventsCollection()
    heads = _FakeHeadsCollection()
    storage = MongoAG2StreamStorage(app_id="app_1", events_collection=events, heads_collection=heads)
    stream = MemoryStream(storage=storage, id=stream_id_for_run("app_1", "chat_3"))
    context = SimpleNamespace(stream=stream)

    await storage.save_event(HumanInputRequest("one"), context)

    update = heads.find_one_and_update_calls[0][1]
    assert update["$inc"] == {"next_sequence": 1}
    assert "next_sequence" not in update["$set"]
    assert "next_sequence" not in update["$setOnInsert"]


@pytest.mark.asyncio
async def test_ag2_stream_storage_creates_ttl_index_on_events(monkeypatch) -> None:
    """_ensure_indexes creates a TTL index on created_at with the configured TTL."""
    monkeypatch.setenv("AG2_STREAM_EVENT_TTL_DAYS", "7")
    events = _FakeEventsCollection()
    heads = _FakeHeadsCollection()
    storage = MongoAG2StreamStorage(app_id="app_ttl", events_collection=events, heads_collection=heads)
    context = SimpleNamespace(stream=SimpleNamespace(id=stream_id_for_run("app_ttl", "chat_ttl")))

    await storage.save_event(HumanInputRequest("ping"), context)

    ttl_call = next(
        (call for call in events.index_calls if call[0] == [("created_at", 1)]),
        None,
    )
    assert ttl_call is not None, "No TTL index created on created_at"
    assert ttl_call[1].get("expireAfterSeconds") == 7 * 86400
    assert ttl_call[1].get("name") == "ag2_stream_events_ttl"


@pytest.mark.asyncio
async def test_ag2_stream_storage_skips_ttl_index_when_disabled(monkeypatch) -> None:
    """AG2_STREAM_EVENT_TTL_DAYS=0 disables TTL index creation."""
    monkeypatch.setenv("AG2_STREAM_EVENT_TTL_DAYS", "0")
    events = _FakeEventsCollection()
    heads = _FakeHeadsCollection()
    storage = MongoAG2StreamStorage(app_id="app_nottl", events_collection=events, heads_collection=heads)
    context = SimpleNamespace(stream=SimpleNamespace(id=stream_id_for_run("app_nottl", "chat_nottl")))

    await storage.save_event(HumanInputRequest("ping"), context)

    ttl_call = next(
        (call for call in events.index_calls if call[0] == [("created_at", 1)]),
        None,
    )
    assert ttl_call is None, "TTL index should not be created when TTL_DAYS=0"

