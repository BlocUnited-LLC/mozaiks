"""Check the driver's actual BSON codec, including a nested reservation deadline."""

from datetime import UTC, datetime, timedelta

from bson import BSON
from pymongo import MongoClient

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
