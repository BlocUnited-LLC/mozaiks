"""Check the driver's actual BSON codec, including a nested reservation deadline."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from bson import BSON
from bson.codec_options import CodecOptions
from pymongo import MongoClient

from mozaiksai.core.runtime.persistence import next_record_timestamp
from mozaiksai.core.runtime.persistence.mongo import MongoPersistenceContext


def test_module_deadlines_round_trip_in_utc_without_changing_the_shared_client():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    expiry = now + timedelta(minutes=2)
    payload = BSON.encode({"pending": [{"expires_at": expiry}]})
    with MongoClient("mongodb://127.0.0.1:27017", connect=False) as client:
        ctx = MongoPersistenceContext(app_id="test-app", database_name="test", client=client)
        original = client["test"][ctx.collection_name("schedule", "slots")]
        assert payload.decode(codec_options=original.codec_options)["pending"][0]["expires_at"].tzinfo is None
        collection = ctx.collection("schedule", "slots")
        deadline = payload.decode(codec_options=collection._collection.codec_options)["pending"][0]["expires_at"]
        assert deadline == expiry
        assert deadline > now
        assert collection._collection.name == original.name
        assert not original.codec_options.tz_aware


def test_stored_version_survives_bson_and_advances_even_when_the_clock_is_behind():
    codec = CodecOptions(tz_aware=True, tzinfo=UTC)
    previous = datetime(2099, 1, 1, 1, 59, 59, 999000, tzinfo=timezone(timedelta(hours=2)))
    version = next_record_timestamp(previous)
    assert version == datetime(2099, 1, 1, tzinfo=UTC)
    assert version.tzinfo is UTC
    assert next_record_timestamp(version) == version + timedelta(milliseconds=1)
    fresh = next_record_timestamp(datetime(2000, 1, 1, tzinfo=UTC))
    assert BSON.encode({"version": fresh}).decode(codec_options=codec)["version"] == fresh
    with pytest.raises(ValueError, match="timezone-aware"):
        next_record_timestamp(datetime(2026, 1, 1))
