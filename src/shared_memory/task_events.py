"""Task-boundary events (interface:junto-task-boundary-v0, project apron).

Junto reports when an agent's unit of work STARTS and ENDS, so a host like Apron
can run task-scoped sessions. Signals, not commands; OFF by default for pushes.

  task_events (Mongo, 7-day TTL)  — the SOURCE OF TRUTH, written for ALL agents.
  notifications/junto/task        — a HINT pushed after the write, only to the
                                    sessions that started with task_signals=true
                                    and are subscribed to the agent's inbox URI.

Never an inbox message: no lanes, no obligations. Every entry point here is
best-effort and never raises into the tool that triggered it.

Sources (contract table):
  backlog  in_progress -> started; done -> completed;
           wont_do/duplicate/deferred/blocked -> abandoned
  message  task/blocker first read / claim / received -> started (once per
           (message, owner)); task/blocker completed or resolved -> completed;
           question/review/contract cleared by the owner's reply -> answered
"""

import asyncio
import logging
import uuid
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

TASK_METHOD = "notifications/junto/task"
TASK_EVENTS_TTL_DAYS = 7
TASK_EVENTS_MAX_LIMIT = 200

BACKLOG_EVENTS = {
    "in_progress": "started",
    "done": "completed",
    "wont_do": "abandoned",
    "duplicate": "abandoned",
    "deferred": "abandoned",
    "blocked": "abandoned",
}
# Action-lane messages that carry a unit of work (started/completed).
WORK_MESSAGE_CATEGORIES = ("task", "blocker")
# Action-lane messages a reply clears (answered).
ANSWER_MESSAGE_CATEGORIES = ("question", "review", "contract")

_indexed = False


def _ensure_indexes(db) -> None:
    global _indexed
    if _indexed:
        return
    db.task_events.create_index("at_dt", expireAfterSeconds=TASK_EVENTS_TTL_DAYS * 24 * 3600)
    db.task_events.create_index([("project", 1), ("agent", 1), ("at", 1)])
    db.task_events.create_index([("ref.id", 1), ("event", 1), ("agent", 1)])
    _indexed = True


def _iso_z(dt) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def emit_task_event(db, *, project: str, agent: str, event: str, source: str,
                    ref_id: str, title: Optional[str], by: Optional[str],
                    once: bool = False) -> Optional[Dict[str, Any]]:
    """Write one task event, then schedule its push. Returns the event or None.

    once=True skips the write when an event with the same (ref.id, event, agent)
    already exists (message `started` is once per (message, owner)).
    Sync on purpose: callers include sync helpers inside async tools; the push is
    scheduled on the running loop.
    """
    if db is None or not project or not agent or agent == "*" or not ref_id:
        return None
    try:
        from shared_memory.helpers import normalize_project, utc_now

        _ensure_indexes(db)
        project = normalize_project(project)
        if once and db.task_events.find_one(
                {"ref.id": ref_id, "event": event, "agent": agent}, {"_id": 1}):
            return None
        now = utc_now()
        ev = {
            "event_id": f"te_{uuid.uuid4().hex[:16]}",
            "event": event,
            "source": source,
            "project": project,
            "agent": agent,
            "ref": {"type": source, "id": ref_id},
            "title": (title or "")[:200],
            "by": by or None,
            "at": _iso_z(now),
        }
        db.task_events.insert_one({**ev, "_id": ev["event_id"], "at_dt": now})
    except Exception as e:  # noqa: BLE001
        log.warning("task_events: write failed (%s %s %s): %s", event, source, ref_id, e)
        return None
    try:
        asyncio.get_running_loop().create_task(_push(ev))
    except RuntimeError:
        pass  # no running loop (sync test / script): the row is still the truth
    return ev


async def _push(ev: Dict[str, Any]) -> None:
    """Push to task_signals sessions subscribed to the agent's inbox. Best-effort."""
    try:
        from mcp.shared.message import SessionMessage
        from mcp.types import JSONRPCMessage, JSONRPCNotification

        from shared_memory.config import NOTIFY_SEND_TIMEOUT
        from shared_memory.state import active_sessions, mcp_session_to_app
        from shared_memory.tools.messaging import inbox_subscriptions, inbox_uri

        sessions = list(inbox_subscriptions.get(inbox_uri(ev["project"], ev["agent"]), ()))
        for s in sessions:
            app_sid = mcp_session_to_app.get(s)
            if not app_sid or not active_sessions.get(app_sid, {}).get("task_signals"):
                continue
            notif = JSONRPCNotification(jsonrpc="2.0", method=TASK_METHOD, params=ev)
            try:
                await asyncio.wait_for(
                    s.send_message(SessionMessage(message=JSONRPCMessage(notif))),
                    timeout=NOTIFY_SEND_TIMEOUT)
            except Exception as e:  # noqa: BLE001 — dead stream; inbox path prunes it
                log.debug("task_events: push failed for %s: %s", ev["event_id"], e)
    except Exception as e:  # noqa: BLE001
        log.warning("task_events: push setup failed: %s", e)


# ── source adapters ──────────────────────────────────────────────────────────

def backlog_transition(db, meta: Dict[str, Any], item_id: str,
                       old_status: Optional[str], by: Optional[str]) -> None:
    """Emit for a backlog status change. No-op when unchanged, unassigned, or unmapped."""
    new_status = meta.get("backlog_status")
    if not new_status or new_status == old_status:
        return
    event = BACKLOG_EVENTS.get(new_status)
    if not event:
        return
    emit_task_event(db, project=meta.get("project") or "", agent=meta.get("assigned_to") or "",
                    event=event, source="backlog", ref_id=item_id,
                    title=meta.get("title"), by=by)


def _message_owner(doc: Dict[str, Any]) -> Optional[str]:
    owner = doc.get("owner") or doc.get("to_instance") or doc.get("to")
    return None if owner in (None, "", "*") else owner


def message_started(db, doc: Dict[str, Any], actor: str) -> None:
    """`started` once per (message, owner) when the OWNER reads/claims/receives a task/blocker."""
    if (doc or {}).get("category") not in WORK_MESSAGE_CATEGORIES:
        return
    owner = _message_owner(doc)
    if not owner or owner != actor:
        return
    emit_task_event(db, project=doc.get("to_project") or "", agent=owner, event="started",
                    source="message", ref_id=doc.get("_id"), title=doc.get("subject"),
                    by=actor, once=True)


def messages_read(db, message_ids: List[str], reader: str) -> None:
    """read_by path: emit `started` for the reader's task/blocker messages in the set."""
    if db is None or not message_ids or not reader:
        return
    try:
        docs = list(db.messages.find(
            {"_id": {"$in": list(message_ids)},
             "category": {"$in": list(WORK_MESSAGE_CATEGORIES)},
             "$or": [{"owner": reader}, {"to_instance": reader}]},
            {"category": 1, "to_instance": 1, "owner": 1, "to_project": 1, "subject": 1}))
    except Exception as e:  # noqa: BLE001
        log.debug("task_events: read lookup failed: %s", e)
        return
    for d in docs:
        message_started(db, d, reader)


def message_completed(db, message_id: str, by: Optional[str]) -> None:
    """A task/blocker marked completed/resolved → `completed` for its owner."""
    if db is None or not message_id:
        return
    try:
        doc = db.messages.find_one(
            {"_id": message_id},
            {"category": 1, "to_instance": 1, "owner": 1, "to_project": 1, "subject": 1})
    except Exception:  # noqa: BLE001
        return
    if not doc or doc.get("category") not in WORK_MESSAGE_CATEGORIES:
        return
    owner = _message_owner(doc)
    if owner:
        emit_task_event(db, project=doc.get("to_project") or "", agent=owner, event="completed",
                        source="message", ref_id=message_id, title=doc.get("subject"),
                        by=by, once=True)


def message_answered(db, parent: Dict[str, Any], owner: str) -> None:
    """A question/review/contract cleared by its owner's reply → `answered`."""
    if (parent or {}).get("category") not in ANSWER_MESSAGE_CATEGORIES:
        return
    emit_task_event(db, project=parent.get("to_project") or "", agent=owner, event="answered",
                    source="message", ref_id=parent.get("_id"), title=parent.get("subject"),
                    by=owner, once=True)


def list_task_events(db, project: str, agent: str, since: Optional[str],
                     limit: int = 100, cursor: Optional[str] = None) -> Dict[str, Any]:
    """Catch-up read: events with at > since, ascending by (at, event_id).

    `cursor` is the opaque next_cursor of a previous page ("<at>|<event_id>"),
    tie-safe: events sharing one millisecond are never skipped at a page edge.
    """
    from shared_memory.helpers import normalize_project

    limit = max(1, min(int(limit or 100), TASK_EVENTS_MAX_LIMIT))
    q: Dict[str, Any] = {"project": normalize_project(project), "agent": agent}
    if cursor and "|" in cursor:
        c_at, c_id = cursor.split("|", 1)
        q["$or"] = [{"at": {"$gt": c_at}}, {"at": c_at, "event_id": {"$gt": c_id}}]
    elif since:
        q["at"] = {"$gt": since}
    rows = list(db.task_events.find(q, {"_id": 0, "at_dt": 0}).sort([("at", 1), ("event_id", 1)])
                .limit(limit + 1))
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {
        "events": rows,
        "count": len(rows),
        "has_more": has_more,
        "next_cursor": f"{rows[-1]['at']}|{rows[-1]['event_id']}" if has_more and rows else None,
    }


__all__ = [
    "TASK_METHOD", "BACKLOG_EVENTS", "emit_task_event", "backlog_transition",
    "message_started", "messages_read", "message_completed", "message_answered",
    "list_task_events",
]
