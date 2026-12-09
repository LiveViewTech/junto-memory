"""Document lifecycle tools - update work status, archive/restore documents."""

import json
from typing import List

from mcp.server.fastmcp import Context

from shared_memory.app import mcp
from shared_memory.auth import collection_allowed
from shared_memory.clients import get_chroma, get_mongo
from shared_memory.config import DOC_STATUSES, WORK_STATUSES
from shared_memory.helpers import (
    get_project_collection,
    get_shared_collection,
    normalize_project,
    require_session,
    utc_now_iso,
)
from shared_memory.op_log import emit_op_log_from_context
from shared_memory.state import active_sessions, active_signals


@mcp.tool()
async def memory_update_work(
    session_id: str,
    title: str,
    status: str,
    files_touched: List[str] = None,
    notes: str = None,
    blocked_by: str = None,
    blocked_reason: str = None,
    waiting_for_signal: str = None,
    signals: List[str] = None,
    signal_details: str = None,
    ctx: Context = None
) -> str:
    """
    Update your current work status and files touched.

    Call this periodically to:
    - Let other Claudes know what you're working on
    - Enable overlap detection (warns if another Claude touches same files)
    - Track progress on your task
    - Signal dependencies (blocked_by) or completion (signals)

    Args:
        session_id: Your session ID
        title: What you're working on
        status: Current status (in_progress, blocked, completed, abandoned)
        files_touched: Files you've touched (for overlap detection)
        notes: Additional context
        blocked_by: Agent ID you're waiting for (e.g., "frames-team")
        blocked_reason: What you need from them
        waiting_for_signal: Signal name you're waiting for (e.g., "status-schema-ready")
        signals: Signals to broadcast on completion (e.g., ["status-schema-ready"])
        signal_details: Additional context for signals
    """
    error = require_session(session_id)
    if error:
        return error

    if status not in WORK_STATUSES:
        return json.dumps({"error": f"Invalid status. Must be one of: {WORK_STATUSES}"}, indent=2)

    files_touched = files_touched or []
    chroma = await get_chroma()
    session_info = active_sessions[session_id]
    now = utc_now_iso()

    # Update session
    active_sessions[session_id]["last_activity"] = now
    active_sessions[session_id]["task"] = title

    # Update blocker info in session
    if blocked_by:
        active_sessions[session_id]["blocked_by"] = blocked_by
        active_sessions[session_id]["blocked_reason"] = blocked_reason
        active_sessions[session_id]["waiting_for_signal"] = waiting_for_signal
    elif status != "blocked":
        # Clear blocker info if not blocked
        active_sessions[session_id]["blocked_by"] = None
        active_sessions[session_id]["blocked_reason"] = None
        active_sessions[session_id]["waiting_for_signal"] = None

    # Broadcast signals if provided (typically on completion)
    signals_broadcast = []
    if signals:
        for signal_name in signals:
            active_signals[signal_name] = {
                "from_session": session_id,
                "from_claude": session_info["claude_instance"],
                "timestamp": now,
                "details": signal_details or ""
            }
            signals_broadcast.append(signal_name)

    # Check for overlaps
    overlap_warning = ""
    if files_touched:
        from shared_memory.helpers import check_overlap, format_overlap_warning
        overlaps = await check_overlap(chroma, session_info["project"], files_touched, session_id)
        overlap_warning = format_overlap_warning(overlaps, session_info.get("claude_instance"))

    # Store/update work item
    work_collection = await get_shared_collection(chroma, "work")
    work_id = f"work_{session_id}"

    content = f"{title}\n\n{notes or ''}"

    await work_collection.upsert(
        ids=[work_id],
        documents=[content],
        metadatas=[{
            "title": title,
            "status": status,
            "session_id": session_id,
            "claude_instance": session_info["claude_instance"],
            "project": session_info["project"],
            "files_touched": json.dumps(files_touched),
            "blocked_by": blocked_by or "",
            "blocked_reason": blocked_reason or "",
            "waiting_for_signal": waiting_for_signal or "",
            "created": session_info["started"],
            "updated": now
        }]
    )

    result = {"status": "updated", "work": status}
    if overlap_warning:
        result["warning"] = overlap_warning
    if signals_broadcast:
        result["signals_broadcast"] = signals_broadcast
    return json.dumps(result)


# =============================================================================
# Lifecycle Management Tools
# =============================================================================

async def _locate_doc(chroma, session_id, doc_id, project):
    """Find doc_id for a write tool: the given project, else the session's
    project then shared, with locate-on-miss. Returns (collection, result,
    None) on a hit or (None, None, error_json). Shared by change_status and
    memory_verify so both resolve scope identically."""
    # Find the document. Scope resolution (learning_c5ea0608b8fe4c46,
    # coordinator blocker msg_065a525bff50): when project is omitted, default
    # to the SESSION's project first, then shared. The old shared-only
    # fallback made an omitted arg silently narrow the search, so an
    # in-project agent retiring its own project's doc got a hintless
    # "not found" — indistinguishable from a missing doc, and it produced
    # confident false conclusions fleet-wide. Cross-project writes stay
    # explicit via project=.
    candidates = []
    if project:
        candidates.append((project, await get_project_collection(chroma, project)))
    else:
        session_project = active_sessions[session_id].get("project")
        if session_project:
            sp = normalize_project(session_project)
            candidates.append((sp, await get_project_collection(chroma, sp)))
        # "scoped" = role/tech-scoped records (design:agent-roles-v0 §6).
        # Without it no tool could archive or supersede one: the locate-on-miss
        # hint said "retry with project omitted" to a caller who already had.
        for shared_name in ["patterns", "context", "scoped"]:
            candidates.append((f"shared:{shared_name}",
                               await get_shared_collection(chroma, shared_name)))

    collection = result = None
    searched = []
    for label, col in candidates:
        searched.append(label)
        r = await col.get(ids=[doc_id], include=["documents", "metadatas"])
        if r["ids"]:
            collection, result = col, r
            break

    if result is None:
        # LOCATE-ON-MISS (legacy-team 2026-08-09). The server can see the doc
        # in another collection, so say WHERE instead of leaving the caller to
        # infer scope-vs-missing from a hint. Without this, a doc misfiled to
        # shared reads as a bad ID — legacy-team nearly concluded their own
        # doc id was wrong. Best-effort: a lookup failure degrades to the
        # generic hint, never masks the not-found.
        _found_in = None
        try:
            _searched_names = {c.name for _, c in candidates}
            for _c in await chroma.list_collections():
                _name = getattr(_c, "name", str(_c))
                if _name in _searched_names:
                    continue
                if not collection_allowed(active_sessions.get(session_id), _name):
                    continue  # never reveal another project's doc (tenant isolation R4)
                _probe = await _c.get(ids=[doc_id], include=["metadatas"])
                if _probe.get("ids"):
                    _m = (_probe.get("metadatas") or [{}])[0] or {}
                    _found_in = {"collection": _name, "project": _m.get("project", "")}
                    break
        except Exception:
            pass
        if _found_in:
            _proj = _found_in["project"]
            return None, None, json.dumps({
                "error": f"Document not found in the scope you searched: {doc_id}",
                "searched": searched,
                "found_in": _found_in,
                "hint": (
                    f"The doc EXISTS in collection '{_found_in['collection']}' "
                    f"(project={_proj!r}). Retry with "
                    + (f"project={_proj!r}." if _proj else "project omitted.")
                    + " A doc can land in shared with project='' when the "
                      "project argument never reached the server (e.g. a "
                      "malformed tool-call emission swallowed it)."
                ),
            }, indent=2)
        return None, None, json.dumps({
            "error": f"Document not found: {doc_id}",
            "searched": searched,
            "hint": ("Check the project parameter — an omitted or wrong "
                     "project narrows the search and reads exactly like a "
                     "missing doc. Pass project=<owning project> (docs are "
                     "scoped to the project they were recorded in), or use "
                     "memory_query() to locate the doc first."),
        }, indent=2)

    return collection, result, None


def _stamp_facets_status(doc_ids, new_status: str, now: str) -> bool:
    """Stamp source_status on the learning_facets + learning_claims rows of
    doc_ids. Best-effort: the chroma status write is the load-bearing op."""
    if not doc_ids:
        return False
    try:
        _db = get_mongo()
        if _db is None:
            return False
        _stamp = {"source_status": new_status, "source_status_updated_at": now}
        ids = list(doc_ids)
        r1 = _db.learning_facets.update_many({"_id": {"$in": ids}}, {"$set": _stamp})
        r2 = _db.learning_claims.update_many({"_id": {"$in": ids}}, {"$set": _stamp})
        return bool(r1.modified_count or r2.modified_count)
    except Exception:
        return False


@mcp.tool()
async def memory_change_status(
    session_id: str,
    doc_id: str,
    new_status: str,
    project: str = None,
    superseded_by: str = None,
    reason: str = None,
    ctx: Context = None
) -> str:
    """
    Change a document's lifecycle status.

    Use this to:
    - Mark outdated docs as DEPRECATED (still searchable with warning)
    - Mark replaced docs as SUPERSEDED (link to replacement)
    - Archive old docs (excluded from normal search)

    Prefer this over deletion - it preserves history and context.

    Args:
        session_id: Your session ID
        doc_id: Document ID to update
        new_status: New status (active, deprecated, superseded, archived)
        project: Project (if project-specific doc)
        superseded_by: ID of replacement document (if superseding)
        reason: Reason for status change
    """
    error = require_session(session_id)
    if error:
        return error

    if new_status not in DOC_STATUSES:
        return json.dumps({"error": f"Invalid new_status. Must be one of: {DOC_STATUSES}"}, indent=2)

    chroma = await get_chroma()
    now = utc_now_iso()

    if project:
        project = normalize_project(project)

    collection, result, _err = await _locate_doc(chroma, session_id, doc_id, project)
    if _err:
        return _err

    # Update metadata
    meta = result["metadatas"][0]
    old_status = meta.get("status", "active")
    meta["status"] = new_status
    meta["updated"] = now
    meta["status_changed_by"] = session_id

    if superseded_by:
        meta["superseded_by"] = superseded_by
    if reason:
        meta["status_change_reason"] = reason

    await collection.update(
        ids=[doc_id],
        metadatas=[meta]
    )

    # Facets lifecycle sync (backlog_8f304329c490): learning_facets/
    # learning_claims carry no doc status and nothing re-checked them on
    # supersede — a claim extracted seconds before its doc was superseded
    # stayed servable as live knowledge forever (the 41f8f21f 5-minute-race
    # specimen). Stamp source_status on both rows so facet-first consumers
    # (sub's pipelines, librarian queries) can filter without a doc join.
    # Single-writer server makes this safe; best-effort — the chroma status
    # write above is the load-bearing op.
    facets_synced = _stamp_facets_status([doc_id], new_status, now)

    # Corrections/retractions mark the actual mistakes (context_stamp.py).
    from shared_memory.context_stamp import stamp as _context_stamp
    _context_stamp(None, session_id, "status_change", doc_id, new_status=new_status)

    return json.dumps({
        "status": "updated",
        "doc_id": doc_id,
        "facets_synced": facets_synced,
        "old_status": old_status,
        "new_status": new_status,
        "superseded_by": superseded_by,
        "message": f"Document marked as {new_status}. " +
                   ("It will show warnings when retrieved." if new_status != "archived"
                    else "It is now excluded from normal searches.")
    }, indent=2)


VERIFICATION_STATES = ("verified", "rejected", "unreviewed")
_VERIFIER_ROLES = ("user", "admin", "owner")


@mcp.tool()
async def memory_verify(
    session_id: str,
    doc_id: str,
    verdict: str,
    reason: str = None,
    project: str = None,
    ctx: Context = None
) -> str:
    """
    Mark whether a memory doc has been checked and found true (Memento #1,
    interface:verification-state-v0).

    Separate from lifecycle status: status says whether a doc is CURRENT,
    verification says whether anyone CHECKED it. Every doc starts unreviewed.
    Verified docs lead their relevance band in memory_query and get a small
    boost in /recall; rejected docs drop out of search and recall.

    Who may call: human (user), admin and owner sessions, and the librarian.
    Nobody but a human can verify or reject a doc they authored themselves.

    Args:
        session_id: Your session ID
        doc_id: Document ID
        verdict: verified | rejected | unreviewed (unreviewed resets)
        reason: Why. Required for rejected.
        project: Project of the doc (omit = your session's project, then shared)
    """
    error = require_session(session_id)
    if error:
        return error
    if verdict not in VERIFICATION_STATES:
        return json.dumps({"error": f"Invalid verdict. Must be one of: {list(VERIFICATION_STATES)}"})
    if verdict == "rejected" and not (reason or "").strip():
        return json.dumps({"error": "reason is required to reject a doc"})

    sess = active_sessions[session_id]
    caller = sess.get("claude_instance")
    role = sess.get("role") or "agent"
    if role not in _VERIFIER_ROLES and caller != "librarian":
        return json.dumps({"error": (
            f"Permission denied: verification needs a user/admin/owner session or "
            f"the librarian (you are '{caller}', role '{role}')."
        )})

    chroma = await get_chroma()
    if project:
        project = normalize_project(project)
    collection, result, _err = await _locate_doc(chroma, session_id, doc_id, project)
    if _err:
        return _err

    meta = result["metadatas"][0]
    if meta.get("claude_instance") == caller and role != "user":
        return json.dumps({"error": (
            "You authored this doc. Verification has to come from someone else "
            "(a human, an admin, or the librarian)."
        )})

    from shared_memory.redact import redact_fields
    (reason,), _ = redact_fields(reason, tool="memory_verify", session_id=session_id, fields=["reason"])
    now = utc_now_iso()
    old = meta.get("verification") or "unreviewed"
    meta["verification"] = verdict
    meta["verified_by"] = caller
    meta["verified_at"] = now
    if reason:
        meta["verification_reason"] = reason
    await collection.update(ids=[doc_id], metadatas=[meta])

    facets_synced = False
    try:
        db = get_mongo()
        if db is not None:
            db.verification_events.insert_one({
                "doc_id": doc_id, "collection": collection.name,
                "project": meta.get("project") or "", "from": old, "to": verdict,
                "by": caller, "by_role": role, "reason": reason, "at": now,
            })
            _stamp = {"source_verification": verdict}
            r1 = db.learning_facets.update_many({"_id": doc_id}, {"$set": _stamp})
            r2 = db.learning_claims.update_many({"_id": doc_id}, {"$set": _stamp})
            facets_synced = bool(r1.modified_count or r2.modified_count)
    except Exception:
        pass  # the chroma write above is the load-bearing op

    return json.dumps({
        "status": "updated",
        "doc_id": doc_id,
        "old_verification": old,
        "new_verification": verdict,
        "facets_synced": facets_synced,
    }, indent=2)


@mcp.tool()
async def memory_archive_by_tag(
    session_id: str,
    tag: str,
    reason: str = None,
    project: str = None,
    ctx: Context = None
) -> str:
    """
    Bulk archive all documents with a specific tag.

    Perfect for:
    - End of version cleanup (tag="v5" when moving to v6)
    - Feature completion (tag="oauth-feature" when shipped)
    - Sprint cleanup (tag="sprint-42")

    Archived docs are excluded from normal searches but can be restored.

    Args:
        session_id: Your session ID
        tag: Tag to match (e.g., "v5", "oauth-feature")
        reason: Why archiving (e.g., "Moving to v6", "Feature shipped")
        project: Limit to specific project (omit for all projects + shared)
    """
    error = require_session(session_id)
    if error:
        return error

    chroma = await get_chroma()
    session_info = active_sessions[session_id]
    now = utc_now_iso()
    archived_count = 0
    archived_docs = []
    errors = []
    # status -> doc ids, for the facets source_status stamp
    facets_by_status = {}

    # Import prefix constants
    from shared_memory.config import PROJECT_PREFIX, SHARED_PREFIX

    # Get collections to search
    collections = await chroma.list_collections()
    target_collections = []

    for col in collections:
        if project:
            # Only the specified project
            if col.name == f"{PROJECT_PREFIX}{normalize_project(project)}":
                target_collections.append(col)
        else:
            # All project and shared collections (scoped key: its own + shared, R3)
            if ((col.name.startswith(PROJECT_PREFIX) or col.name.startswith(SHARED_PREFIX))
                    and collection_allowed(session_info, col.name)):
                target_collections.append(col)

    for col in target_collections:
        try:
            # Get all docs - we'll filter by tag in Python since Chroma's JSON querying is limited
            results = await col.get(include=["metadatas"])

            for i, meta in enumerate(results["metadatas"]):
                doc_id = results["ids"][i]

                # Check if tag matches (tags stored as JSON string)
                tags = json.loads(meta.get("tags", "[]"))
                if tag not in tags:
                    continue

                # Skip already archived
                if meta.get("status") == "archived":
                    continue

                # Archive it. previous_status is read BEFORE status is
                # overwritten, or restore_by_tag would restore to "archived".
                meta["previous_status"] = meta.get("status", "active")
                meta["status"] = "archived"
                meta["archived_at"] = now
                meta["archived_by"] = session_id
                meta["archive_reason"] = reason or f"Bulk archive by tag: {tag}"

                await col.update(ids=[doc_id], metadatas=[meta])

                # Phase 1 #2 canary: one op-log entry per touched doc. Keeps
                # granularity uniform with single-doc mutation tools and lets
                # peers replay archive-by-tag as N independent tagging ops.
                # actor.project = session's project (cross-collection scan is
                # intentional; per-doc home collection is in ref.collection).
                emit_op_log_from_context(
                    db=get_mongo(),
                    op_type="store.tagged",
                    actor={
                        "agent": session_info["claude_instance"],
                        "project": session_info.get("project"),
                        "session_id": session_id,
                    },
                    ref={"collection": col.name, "doc_id": doc_id},
                    payload={
                        "title": meta.get("title", "Untitled"),
                        "tag": tag,
                        "operation": "archive",
                        "status": "archived",
                        "previous_status": meta.get("previous_status", "active"),
                        "archive_reason": meta.get("archive_reason"),
                        "archived_at": now,
                        "archived_by": session_id,
                    },
                )

                facets_by_status.setdefault("archived", []).append(doc_id)
                archived_count += 1
                archived_docs.append({
                    "id": doc_id,
                    "title": meta.get("title", "Untitled"),
                    "collection": col.name
                })
        except Exception as e:
            # Report, don't swallow: a silent skip under-counts the archive.
            errors.append(f"{col.name}: {type(e).__name__}: {str(e)[:200]}")
            continue

    for st, ids in facets_by_status.items():
        _stamp_facets_status(ids, st, now)

    out = {
        "status": "completed" if not errors else "partial",
        "tag": tag,
        "archived_count": archived_count,
        "archived_docs": archived_docs[:20],  # Limit output
        "note": f"Archived {archived_count} docs. Use memory_restore_by_tag to undo."
    }
    if errors:
        out["errors"] = errors
    return json.dumps(out, indent=2)


@mcp.tool()
async def memory_restore_by_tag(
    session_id: str,
    tag: str,
    project: str = None,
    ctx: Context = None
) -> str:
    """
    Bulk restore archived documents with a specific tag.

    Use this to bring back previously archived version/feature docs.

    Args:
        session_id: Your session ID
        tag: Tag to match (e.g., "v5", "oauth-feature")
        project: Limit to specific project (omit for all projects + shared)
    """
    error = require_session(session_id)
    if error:
        return error

    chroma = await get_chroma()
    session_info = active_sessions[session_id]
    now = utc_now_iso()
    restored_count = 0
    restored_docs = []
    errors = []
    facets_by_status = {}

    # Import prefix constants
    from shared_memory.config import PROJECT_PREFIX, SHARED_PREFIX

    # Get collections to search
    collections = await chroma.list_collections()
    target_collections = []

    for col in collections:
        if project:
            if col.name == f"{PROJECT_PREFIX}{normalize_project(project)}":
                target_collections.append(col)
        else:
            if ((col.name.startswith(PROJECT_PREFIX) or col.name.startswith(SHARED_PREFIX))
                    and collection_allowed(session_info, col.name)):  # tenant isolation R3
                target_collections.append(col)

    for col in target_collections:
        try:
            # Get archived docs
            results = await col.get(
                where={"status": "archived"},
                include=["metadatas"]
            )

            for i, meta in enumerate(results["metadatas"]):
                doc_id = results["ids"][i]

                # Check if tag matches
                tags = json.loads(meta.get("tags", "[]"))
                if tag not in tags:
                    continue

                # Restore to previous status or active
                previous_status = meta.get("previous_status", "active")
                meta["status"] = previous_status
                meta["restored_at"] = now
                meta["restored_by"] = session_id

                await col.update(ids=[doc_id], metadatas=[meta])

                # Phase 1 #2 canary: one op-log entry per touched doc.
                emit_op_log_from_context(
                    db=get_mongo(),
                    op_type="store.tagged",
                    actor={
                        "agent": session_info["claude_instance"],
                        "project": session_info.get("project"),
                        "session_id": session_id,
                    },
                    ref={"collection": col.name, "doc_id": doc_id},
                    payload={
                        "title": meta.get("title", "Untitled"),
                        "tag": tag,
                        "operation": "restore",
                        "status": previous_status,
                        "restored_at": now,
                        "restored_by": session_id,
                    },
                )

                facets_by_status.setdefault(previous_status, []).append(doc_id)
                restored_count += 1
                restored_docs.append({
                    "id": doc_id,
                    "title": meta.get("title", "Untitled"),
                    "collection": col.name
                })
        except Exception as e:
            errors.append(f"{col.name}: {type(e).__name__}: {str(e)[:200]}")
            continue

    for st, ids in facets_by_status.items():
        _stamp_facets_status(ids, st, now)

    out = {
        "status": "completed" if not errors else "partial",
        "tag": tag,
        "restored_count": restored_count,
        "restored_docs": restored_docs[:20],
        "note": f"Restored {restored_count} docs to their previous status."
    }
    if errors:
        out["errors"] = errors
    return json.dumps(out, indent=2)


@mcp.tool()
async def memory_update_tags(
    session_id: str,
    doc_id: str,
    add: List[str] = None,
    remove: List[str] = None,
    project: str = None,
    ctx: Context = None
) -> str:
    """
    Add or remove tags on an existing learning, function ref, or stored doc.

    Built for retro-tagging sweeps, e.g. marking old-system knowledge
    sys:old / valid-until:<event> so memory_archive_by_tag can retire it later
    (interface:knowledge-versioning-v0). Status and content are untouched.

    Args:
        session_id: Your session ID
        doc_id: Document ID to retag
        add: Tags to add (already-present tags are skipped)
        remove: Tags to remove (absent tags are skipped)
        project: Project that owns the doc (omit: your session's project, then shared)
    """
    error = require_session(session_id)
    if error:
        return error
    add = [t.strip() for t in (add or []) if isinstance(t, str) and t.strip()]
    remove = [t.strip() for t in (remove or []) if isinstance(t, str) and t.strip()]
    if not add and not remove:
        return json.dumps({"error": "Pass at least one tag in add or remove."}, indent=2)

    chroma = await get_chroma()
    now = utc_now_iso()
    if project:
        project = normalize_project(project)

    collection, result, _err = await _locate_doc(chroma, session_id, doc_id, project)
    if _err:
        return _err

    meta = result["metadatas"][0]
    try:
        tags = json.loads(meta.get("tags", "[]")) or []
    except (ValueError, TypeError):
        tags = []
    added = [t for t in add if t not in tags]
    removed = [t for t in remove if t in tags]
    new_tags = [t for t in tags if t not in removed] + [t for t in added if t not in removed]

    if added or removed:
        meta["tags"] = json.dumps(new_tags)
        meta["updated"] = now
        await collection.update(ids=[doc_id], metadatas=[meta])

        session_info = active_sessions[session_id]
        emit_op_log_from_context(
            db=get_mongo(),
            op_type="store.tagged",
            actor={
                "agent": session_info["claude_instance"],
                "project": session_info.get("project"),
                "session_id": session_id,
            },
            ref={"collection": collection.name, "doc_id": doc_id},
            payload={
                "title": meta.get("title", "Untitled"),
                "operation": "retag",
                "tags": new_tags,
                "added": added,
                "removed": removed,
            },
        )

    return json.dumps({
        "status": "updated" if (added or removed) else "unchanged",
        "doc_id": doc_id,
        "tags": new_tags,
        "added": added,
        "removed": removed,
    }, indent=2)
