"""broadcast_restart_warning must content-push (announce packet), not only
fire resources/updated: post-cutover inbox clients ignore the bare update, so
the warning used to surface only after the restart (msg_cd94ed48c204)."""

import asyncio

from shared_memory import restart
from shared_memory.state import active_sessions
from shared_memory.tools import messaging


class _Msgs:
    def __init__(self):
        self.docs = []

    def insert_one(self, d):
        self.docs.append(d)


class _DB:
    messages = None


def test_restart_warning_carries_announce_packet(monkeypatch):
    db = _DB()
    db.messages = _Msgs()
    monkeypatch.setattr(restart, "get_mongo", lambda: db, raising=False)
    import shared_memory.clients as clients
    monkeypatch.setattr(clients, "get_mongo", lambda: db)
    calls = []

    async def fake_notify(project, agent, packet=None):
        calls.append((project, agent, packet))

    monkeypatch.setattr(messaging, "_notify_inbox_for_send", fake_notify)
    active_sessions.clear()
    active_sessions["s1"] = {"claude_instance": "sageMachine", "project": "cerebro"}
    try:
        out = asyncio.run(restart.broadcast_restart_warning(seconds_until=60, reason="t",
                                                            from_project="junto"))
    finally:
        active_sessions.clear()
    assert out["recipients_count"] == 1
    (project, agent, packet), = calls
    assert (project, agent) == ("cerebro", "sageMachine")
    assert packet["msg_id"] == db.messages.docs[0]["_id"]
    assert packet["mode"] == "inject" and packet["is_system_notice"] is True
