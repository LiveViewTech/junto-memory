"""Context gauge keyed by (project, instance) — interface:context-self-report-v0 v0.3.0,
backlog_0e717705d969. Same-named agents in different projects must not share a row."""

import asyncio
import json
import os
import uuid
from datetime import timedelta

import pytest

import shared_memory.auth as auth
import shared_memory.idle_park as idle_park
import shared_memory.tools.messaging as msg
from shared_memory.context_stamp import current_context, gauge_row, resolve_report_project
from shared_memory.helpers import utc_now
from shared_memory.state import active_sessions


@pytest.fixture
def db():
    url = os.environ.get("JUNTO_TEST_MONGO_URL")
    if not url:
        pytest.skip("JUNTO_TEST_MONGO_URL not set (use a throwaway mongo, not production)")
    from pymongo import MongoClient
    client = MongoClient(url, serverSelectionTimeoutMS=3000)
    try:
        client.admin.command("ping")
    except Exception:
        pytest.skip("test mongo unreachable")
    name = f"test_ctx_pkey_{uuid.uuid4().hex[:8]}"
    d = client[name]
    d.agent_status.create_index([("project", 1), ("instance", 1)], unique=True)
    yield d
    client.drop_database(name)
    client.close()


@pytest.fixture
def sessions():
    added = []

    def add(sid, project, instance, **extra):
        active_sessions[sid] = dict({"project": project, "claude_instance": instance}, **extra)
        added.append(sid)

    yield add
    for sid in added:
        active_sessions.pop(sid, None)


def _report(monkeypatch, db, caller_sid, reports, require_key=False):
    monkeypatch.setattr(msg, "get_mongo", lambda: db)
    monkeypatch.setattr(auth, "REQUIRE_KEY", require_key)
    monkeypatch.setattr(idle_park, "pending_resets_for", lambda db, names: [])
    return json.loads(asyncio.run(msg.memory_report_context(caller_sid, reports=reports)))


# ── resolution ──────────────────────────────────────────────────────────────

def test_resolve_order():
    caller = {"project": "Cerebro", "claude_instance": "reporter"}
    live = {"a": {"project": "apron", "claude_instance": "coordinator"},
            "b": {"project": "nimbus", "claude_instance": "frames-team"},
            "c": {"project": "nimbus", "claude_instance": "frames-team"},
            "p": {"project": "junto", "claude_instance": "frames-team", "is_principal": True}}
    # explicit wins, normalized
    assert resolve_report_project({"instance": "coordinator", "project": "Nimbus"}, caller, live) == "nimbus"
    # caller's own agent -> caller's project
    assert resolve_report_project({"instance": "reporter"}, caller, live) == "cerebro"
    # the only live project for the name (duplicate sessions in one project still count once; principals ignored)
    assert resolve_report_project({"instance": "coordinator"}, caller, live) == "apron"
    assert resolve_report_project({"instance": "frames-team"}, caller, live) == "nimbus"
    # unknown -> unresolved
    assert resolve_report_project({"instance": "ghost"}, caller, live) is None


def test_resolve_ambiguous_is_unresolved():
    live = {"a": {"project": "apron", "claude_instance": "coordinator"},
            "b": {"project": "accounting", "claude_instance": "coordinator"}}
    assert resolve_report_project({"instance": "coordinator"}, {}, live) is None


# ── write path ──────────────────────────────────────────────────────────────

def test_same_name_two_projects_get_two_rows(monkeypatch, db, sessions):
    sessions("rep", "cerebro", "reporter")
    out = _report(monkeypatch, db, "rep", [
        {"instance": "coordinator", "project": "nimbus", "context_tokens": 700_000, "context_window": 1_000_000},
        {"instance": "coordinator", "project": "apron", "context_tokens": 90_000, "context_window": 1_000_000},
    ])
    assert out["reported"] == 2
    rows = {d["project"]: d["context_tokens"] for d in db.agent_status.find({"instance": "coordinator"})}
    assert rows == {"nimbus": 700_000, "apron": 90_000}
    assert db.context_history.count_documents({"instance": "coordinator"}) == 2


def test_unresolved_report_writes_null_project_row(monkeypatch, db, sessions):
    sessions("rep", "cerebro", "reporter")
    _report(monkeypatch, db, "rep", [{"instance": "ghost", "context_tokens": 5_000, "context_window": 200_000}])
    doc = db.agent_status.find_one({"instance": "ghost"})
    assert doc["project"] is None


def test_keyed_self_report_with_foreign_project_is_skipped(monkeypatch, db, sessions):
    sessions("me", "work", "eric", role="agent")
    out = _report(monkeypatch, db, "me", [
        {"instance": "eric", "project": "other", "context_tokens": 1_000, "context_window": 200_000},
        {"instance": "eric", "context_tokens": 2_000, "context_window": 200_000},
    ], require_key=True)
    assert out["reported"] == 1 and out["skipped"] == ["eric (self-report only)"]
    assert db.agent_status.find_one({"instance": "eric"})["project"] == "work"


def test_heartbeat_keys_by_session_project(monkeypatch, db, sessions):
    sessions("hb1", "nimbus", "coordinator")
    sessions("hb2", "apron", "coordinator")
    monkeypatch.setattr(msg, "get_mongo", lambda: db)
    asyncio.run(msg.memory_heartbeat("hb1", status="busy"))
    asyncio.run(msg.memory_heartbeat("hb2", status="idle"))
    rows = {d["project"]: d["status"] for d in db.agent_status.find({"instance": "coordinator"})}
    assert rows == {"nimbus": "busy", "apron": "idle"}


def test_get_agent_status_project_field_and_filter(monkeypatch, db, sessions):
    sessions("rep", "cerebro", "reporter")
    _report(monkeypatch, db, "rep", [
        {"instance": "coordinator", "project": "nimbus", "context_tokens": 700_000, "context_window": 1_000_000},
        {"instance": "coordinator", "project": "apron", "context_tokens": 90_000, "context_window": 1_000_000},
    ])
    both = json.loads(asyncio.run(msg.memory_get_agent_status("rep", instance="coordinator")))
    assert {a["project"] for a in both["agents"]} == {"nimbus", "apron"}
    one = json.loads(asyncio.run(msg.memory_get_agent_status("rep", instance="coordinator", project="Apron")))
    assert [(a["project"], a["context_tokens"]) for a in one["agents"]] == [("apron", 90_000)]


def test_scoped_key_sees_only_its_projects(monkeypatch, db, sessions):
    sessions("rep", "cerebro", "reporter")
    _report(monkeypatch, db, "rep", [
        {"instance": "coordinator", "project": "nimbus", "context_tokens": 700_000, "context_window": 1_000_000},
        {"instance": "coordinator", "project": "apron", "context_tokens": 90_000, "context_window": 1_000_000},
    ])
    sessions("sc", "apron", "viewer", projects=["apron"])
    monkeypatch.setattr(msg, "scoped_projects", lambda info: ["apron"] if info and info.get("projects") else None)
    out = json.loads(asyncio.run(msg.memory_get_agent_status("sc", instance="coordinator")))
    assert [a["project"] for a in out["agents"]] == ["apron"]


# ── readers ─────────────────────────────────────────────────────────────────

def _row(db, project, instance, tokens, age_min=1):
    db.agent_status.insert_one({"project": project, "instance": instance, "context_tokens": tokens,
                                "context_window": 1_000_000,
                                "context_reported_at": (utc_now() - timedelta(minutes=age_min)).isoformat()})


def test_readers_pick_own_project_row(db):
    _row(db, "nimbus", "coordinator", 700_000)
    _row(db, "apron", "coordinator", 90_000)
    assert idle_park._reported_context_tokens(db, "coordinator", project="apron") == 90_000
    assert idle_park._reported_context_tokens(db, "coordinator", project="nimbus") == 700_000
    assert current_context(db, "coordinator", utc_now(), project="apron")["context_tokens"] == 90_000


def test_readers_fall_back_to_unresolved_row(db):
    _row(db, None, "coordinator", 300_000)
    db.agent_status.insert_one({"project": "apron", "instance": "coordinator", "status": "idle"})  # heartbeat only
    assert idle_park._reported_context_tokens(db, "coordinator", project="apron") == 300_000
    assert gauge_row(db, "accounting", "coordinator")["context_tokens"] == 300_000


def test_stale_unresolved_row_does_not_count(db):
    _row(db, None, "coordinator", 300_000, age_min=120)
    assert idle_park._reported_context_tokens(db, "coordinator", project="apron") is None


def test_note_turn_moves_only_that_projects_timer():
    from datetime import datetime, timezone
    idle_park._timers.clear()
    idle_park._timers[("nimbus", "coordinator")] = {"last_real": 0.0, "nudged_at": None}
    idle_park._timers[("Apron", "coordinator")] = {"last_real": 0.0, "nudged_at": None}
    wall = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    try:
        assert idle_park.note_turn("coordinator", wall.isoformat(), now=100.0, now_wall=wall, project="apron")
        assert idle_park._timers[("Apron", "coordinator")]["last_real"] == 100.0
        assert idle_park._timers[("nimbus", "coordinator")]["last_real"] == 0.0
        # unresolved: every project's timer for the name moves (old behaviour)
        assert idle_park.note_turn("coordinator", wall.isoformat(), now=200.0, now_wall=wall)
        assert idle_park._timers[("nimbus", "coordinator")]["last_real"] == 200.0
    finally:
        idle_park._timers.clear()


# ── migration ───────────────────────────────────────────────────────────────

def test_index_migration_from_instance_only(db):
    """An old-shape DB (unique instance index, rows without project) migrates in place."""
    from shared_memory.context_stamp import _ensure_history_indexes
    db.agent_status.drop_indexes()
    db.agent_status.create_index("instance", unique=True)
    db.agent_status.insert_many([{"instance": "coordinator", "context_tokens": 1},
                                 {"instance": "memory", "context_tokens": 2}])
    from shared_memory.clients import _migrate_agent_status_key
    _migrate_agent_status_key(db.agent_status)
    _migrate_agent_status_key(db.agent_status)  # idempotent
    db.agent_status.insert_one({"project": "apron", "instance": "coordinator", "context_tokens": 3})
    assert db.agent_status.count_documents({"instance": "coordinator"}) == 2
    assert gauge_row(db, "nimbus", "coordinator")["context_tokens"] == 1  # legacy row reads as unresolved

    db.context_history.create_index([("instance", 1), ("bucket", 1)], unique=True)
    _ensure_history_indexes(db)
    info = db.context_history.index_information()
    assert "instance_1_bucket_1" not in info and "project_1_instance_1_bucket_1" in info
