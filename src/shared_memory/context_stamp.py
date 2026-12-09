"""Author context-fill stamps on learnings and corrections.

Tom-approved ask (coordinator msg_5b394f48b4d2, 2026-10-12): test whether agent
mistakes cluster at high context fill. The server already receives each
agent's context size every ~60s from the box reporters (memory_report_context
-> agent_status), so the stamp needs no client change.

One row per event in `context_stamps`:
  {doc_id, kind: "learning" | "status_change", new_status?, agent, project,
   ts, context_tokens, context_window, context_reported_at, known}
known=False (tokens/window None, never 0) when the agent has no gauge row or
its last report is older than FRESH_SECONDS.
"""

import logging
from datetime import timedelta
from typing import Any, Dict, Optional

log = logging.getLogger(__name__)

FRESH_SECONDS = 600


# ── Gauge keying (interface:context-self-report-v0 v0.3.0) ─────────────────
# agent_status is keyed by (project, instance). project=None is an
# UNRESOLVED row: a box reporter couldn't tell which project the agent is in.
# Readers take the project row first and fall back to the unresolved one;
# their freshness gates keep stale fallback rows from counting.

def _norm(project):
    from shared_memory.helpers import normalize_project
    return normalize_project(project) if project else None


def gauge_row(db, project, agent: str, projection=None):
    """The (project, agent) agent_status row, else the unresolved row, else None."""
    proj = _norm(project)
    if proj:
        doc = db.agent_status.find_one({"project": proj, "instance": agent}, projection)
        if doc is not None and doc.get("context_tokens") is not None:
            return doc
    return db.agent_status.find_one({"project": None, "instance": agent}, projection)


def resolve_report_project(report: dict, caller: dict, sessions) -> Optional[str]:
    """Project for one memory_report_context item; None = unresolved.

    Order: the report's own `project`; the caller's project when the report
    is for the caller's own agent; the project of the ONLY live (non-
    principal) session carrying that agent name.
    """
    explicit = _norm(report.get("project"))
    if explicit:
        return explicit
    instance = report.get("instance")
    if instance and instance == caller.get("claude_instance") and caller.get("project"):
        return _norm(caller.get("project"))
    projects = {_norm(s.get("project")) for s in list(sessions.values())
                if s.get("claude_instance") == instance and not s.get("is_principal")
                and s.get("project")}
    return projects.pop() if len(projects) == 1 else None


def current_context(db, agent: str, now, project: Optional[str] = None) -> Dict[str, Any]:
    """The agent's freshly reported context, or known=False."""
    from shared_memory.helpers import parse_timestamp

    unknown = {"known": False, "context_tokens": None, "context_window": None,
               "context_reported_at": None}
    if db is None or not agent:
        return unknown
    try:
        doc = gauge_row(db, project, agent,
                        {"context_tokens": 1, "context_window": 1, "context_reported_at": 1})
    except Exception:
        return unknown
    tokens = (doc or {}).get("context_tokens")
    reported = parse_timestamp((doc or {}).get("context_reported_at"))
    if not isinstance(tokens, int) or tokens <= 0 or reported is None:
        return unknown
    if now - reported > timedelta(seconds=FRESH_SECONDS):
        return dict(unknown, context_reported_at=reported)
    window = doc.get("context_window")
    return {"known": True, "context_tokens": tokens,
            "context_window": window if isinstance(window, int) and window > 0 else None,
            "context_reported_at": reported}


def stamp(db, session_id: str, kind: str, doc_id: str,
          new_status: Optional[str] = None) -> None:
    """Record one stamp for the session's agent. db=None fetches the shared
    client inside the guard. Never raises."""
    try:
        from shared_memory.helpers import utc_now
        from shared_memory.state import active_sessions

        if db is None:
            from shared_memory.clients import get_mongo
            db = get_mongo()
        if db is None:
            return
        info = active_sessions.get(session_id) or {}
        agent = info.get("claude_instance")
        now = utc_now()
        row = {"doc_id": doc_id, "kind": kind, "agent": agent,
               "project": info.get("project"), "ts": now}
        if new_status is not None:
            row["new_status"] = new_status
        row.update(current_context(db, agent, now, info.get("project")))
        db.context_stamps.insert_one(row)
    except Exception as e:  # noqa: BLE001
        log.warning("context_stamp: failed for %s (%s)", doc_id, e)


# ── Time-in-band denominator ───────────────────────────────────────────────
# agent_status keeps only the LATEST gauge reading, so "how long did agents
# spend at 400-600K" is unanswerable from it. memory_report_context samples
# into context_history: one row per agent per HISTORY_BUCKET_MINUTES (upsert,
# so ~1/min reporting stays bounded), TTL HISTORY_TTL_DAYS.
HISTORY_BUCKET_MINUTES = 10
HISTORY_TTL_DAYS = 90
_history_indexed = False


def record_history(db, instance: str, tokens: int, window, now, project: Optional[str] = None) -> None:
    """Sample one gauge reading into context_history. Never raises."""
    global _history_indexed
    try:
        if not _history_indexed:
            _history_indexed = True
            try:
                _ensure_history_indexes(db)
            except Exception as e:  # noqa: BLE001 — sampling must not depend on it
                log.warning("context_stamp: context_history index setup failed (%s)", e)
        bucket = now.replace(minute=now.minute - now.minute % HISTORY_BUCKET_MINUTES,
                             second=0, microsecond=0)
        proj = _norm(project)
        db.context_history.update_one(
            {"project": proj, "instance": instance, "bucket": bucket},
            {"$set": {"project": proj, "instance": instance, "bucket": bucket, "ts": now,
                      "context_tokens": tokens, "context_window": window}},
            upsert=True,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("context_stamp: history sample failed for %s (%s)", instance, e)


def _ensure_history_indexes(db) -> None:
    """Unique on (project, instance, bucket); drops the pre-v0.3.0 (instance, bucket) one."""
    info = db.context_history.index_information()
    if "instance_1_bucket_1" in info:
        db.context_history.drop_index("instance_1_bucket_1")
    db.context_history.create_index([("project", 1), ("instance", 1), ("bucket", 1)], unique=True)
    db.context_history.create_index("ts", expireAfterSeconds=HISTORY_TTL_DAYS * 86400)
