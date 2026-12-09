"""Send dedupe keys on the parent (coordinator@apron msg_b07ab108777c).

Two different questions answered with the same text are two replies, not a
duplicate. Parentless identical sends inside 5 minutes still dedupe.
"""

import os
import uuid
from datetime import timedelta

import pytest

from shared_memory.helpers import utc_now
from shared_memory.tools.messaging import find_duplicate_send


@pytest.fixture
def db():
    """Throwaway database on a TEST mongo (JUNTO_TEST_MONGO_URL), never production."""
    url = os.environ.get("JUNTO_TEST_MONGO_URL")
    if not url:
        pytest.skip("JUNTO_TEST_MONGO_URL not set (use a throwaway mongo, not production)")
    from pymongo import MongoClient
    client = MongoClient(url, serverSelectionTimeoutMS=3000)
    try:
        client.admin.command("ping")
    except Exception:
        pytest.skip("test mongo not reachable")
    name = f"dedupe_test_{uuid.uuid4().hex[:8]}"
    try:
        yield client[name]
    finally:
        client.drop_database(name)
        client.close()


def _sent(db, message, in_response_to=None, minutes_ago=1):
    doc = {"_id": f"msg_{uuid.uuid4().hex[:12]}", "to_instance": "asker", "to_project": "apron",
           "from_instance": "bot", "message": message,
           "created_at": utc_now() - timedelta(minutes=minutes_ago)}
    if in_response_to is not None:
        doc["in_response_to"] = in_response_to
    db.messages.insert_one(doc)
    return doc["_id"]


def _dup(db, message, in_response_to=None):
    return find_duplicate_send(db, "asker", "apron", "bot", message, in_response_to, utc_now())


def test_same_text_reply_to_different_parent_is_not_duplicate(db):
    _sent(db, "4", in_response_to="msg_q1")
    assert _dup(db, "4", in_response_to="msg_q2") is None


def test_same_text_reply_to_same_parent_is_duplicate(db):
    first = _sent(db, "4", in_response_to="msg_q1")
    assert _dup(db, "4", in_response_to="msg_q1")["_id"] == first


def test_parentless_identical_send_still_dedupes(db):
    first = _sent(db, "hello")
    assert _dup(db, "hello")["_id"] == first
    # ...but not against a reply carrying the same text
    assert _dup(db, "hello", in_response_to="msg_q9") is None


def test_outside_window_is_not_duplicate(db):
    _sent(db, "hello", minutes_ago=6)
    assert _dup(db, "hello") is None
