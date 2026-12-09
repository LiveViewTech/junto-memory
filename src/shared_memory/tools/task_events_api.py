"""memory_task_events: catch-up read for task-boundary events.

interface:junto-task-boundary-v0 (project apron). The `task_events` collection
is the source of truth; the notifications/junto/task push is only a hint.
"""

import json

from shared_memory import task_events
from shared_memory.app import mcp
from shared_memory.auth import project_allowed
from shared_memory.clients import get_mongo
from shared_memory.helpers import normalize_project, require_session
from shared_memory.state import active_sessions
from shared_memory.tools.projects import _is_project_admin


@mcp.tool()
async def memory_task_events(
    session_id: str,
    agent: str = None,
    project: str = None,
    since: str = None,
    limit: int = 100,
    cursor: str = None,
) -> str:
    """
    Task-boundary events for one agent (interface:junto-task-boundary-v0).

    Events: started / completed / abandoned / answered, from backlog status
    changes and task/blocker/question messages. Kept 7 days, for every agent.
    A host (e.g. Apron) calls this on every (re)connect and after a restart
    warning, passing the last `at` it processed, and dedupes by event_id.

    Args:
        session_id: Your session ID
        agent: Whose events (default: you). Another agent's needs admin/owner
            role or project-admin.
        project: Their project (default: yours)
        since: ISO-8601 UTC; return events with at > since. Omit for all 7 days.
        limit: Max events (default 100, max 200)
        cursor: next_cursor from a previous page (takes precedence over since)

    Returns JSON {events:[{event_id, event, source, project, agent,
    ref:{type,id}, title, by, at}], count, has_more, next_cursor}, ascending
    by `at`.
    """
    error = require_session(session_id)
    if error:
        return error
    db = get_mongo()
    if db is None:
        return json.dumps({"error": "MongoDB unavailable"})

    info = active_sessions[session_id]
    my_instance = info["claude_instance"]
    my_project = normalize_project(info.get("project", ""))
    target_agent = agent or my_instance
    target_project = normalize_project(project) if project else my_project

    if not project_allowed(info, target_project):
        return json.dumps({"error": f"Access denied: no access to project '{target_project}'."})
    if (target_agent, target_project) != (my_instance, my_project):
        is_admin = (info.get("role") in ("admin", "owner", "user")
                    or _is_project_admin(db, target_project, my_instance))
        if not is_admin:
            return json.dumps({"error": (
                f"Permission denied: you are {my_instance}@{my_project}; reading "
                f"{target_agent}@{target_project}'s task events needs admin/owner "
                "role or project-admin.")})

    try:
        out = task_events.list_task_events(db, target_project, target_agent, since,
                                           limit=limit, cursor=cursor)
    except Exception as e:  # noqa: BLE001 — fail loud: catch-up is the source of truth
        return json.dumps({"error": f"task_events read failed: {e}"})
    out.update({"agent": target_agent, "project": target_project})
    return json.dumps(out)
