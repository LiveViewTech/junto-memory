"""Storage tools - store documents and record learnings."""

import json
import logging
from typing import Dict, List

from mcp.server.fastmcp import Context

from shared_memory import claim_gate
from shared_memory import roles as roles_mod
from shared_memory.app import mcp
from shared_memory.clients import get_chroma, get_mongo
from shared_memory.config import MAX_CONTENT_SIZE, MEMORY_TYPES
from shared_memory.helpers import (
    calculate_expiry,
    calculate_relevance,
    check_duplicate,
    check_overlap,
    format_overlap_warning,
    generate_content_hash,
    generate_doc_id,
    get_project_collection,
    get_shared_collection,
    is_expired,
    normalize_project,
    require_session,
    utc_now_iso,
)
from shared_memory.intent import get_current_context_tokens
from shared_memory.op_log import emit_op_log_from_context, fetch_embedding_for_op_log
from shared_memory.state import active_sessions

# Tag the transcript extractor puts on every learning it writes.
TRANSCRIPT_EXTRACT_TAG = "transcript-extract"

logger = logging.getLogger(__name__)


def _resolve_write_scope(scope, project, session_info):
    """Apply the design:agent-roles-v0 write scope.

    Returns (kind, name, project, error). kind is None for the legacy path
    (project given -> project, else global), "project", "global", "role" or
    "tech". For role/tech, `project` comes back as the ORIGIN project (the
    record itself is filed to shared_scoped, not the project collection).
    """
    try:
        registry = (roles_mod.load_registry(get_mongo())
                    if str(scope or "").strip().lower().startswith("role:") else None)
        kind, name = roles_mod.parse_scope(scope, registry)
    except ValueError as e:
        return None, None, project, str(e)
    session_project = normalize_project(session_info.get("project") or "") or None
    if kind == "global":
        if project:
            return None, None, project, ("scope='global' conflicts with project="
                                         f"{project!r}: omit one of them")
        return kind, None, None, None
    if kind in ("project", "role", "tech"):
        return kind, name, project or session_project, None
    return None, None, project, None


def _scoped_metadata(kind, name, origin_project, session_info) -> Dict:
    """Extra Chroma metadata for a role/tech-scoped record."""
    runtime = session_info.get("runtime") or {}
    meta = {
        "scope_key": f"{kind}:{name}",
        "origin_project": origin_project or "",
        "origin_agent": session_info.get("claude_instance", ""),
    }
    if runtime.get("model"):
        meta["authoring_model"] = str(runtime["model"])
    return meta


def _scope_advisory(kind, name, origin_project, text, session_info) -> Dict:
    """Response fields for a role/tech write: where it went + leak warnings."""
    out = {"scope": f"{kind}:{name}"}
    held = session_info.get("roles" if kind == "role" else "tech") or []
    notes = []
    if name not in held:
        notes.append(f"you did not declare {kind} {name!r} at session start; "
                     f"agents holding it will see this record")
    hits = roles_mod.find_leaks(text, roles_mod.leak_terms(get_mongo(), origin_project))
    if hits:
        notes.append(
            f"mentions {', '.join(hits)} (origin project identifiers). A {kind} "
            "record is read by every project's agents with that "
            f"{kind}: strip project/customer details, or re-record it with the "
            "project scope. The librarian reviews scoped records nightly.")
    if notes:
        out["scope_warnings"] = notes
    return out


@mcp.tool()
async def memory_store(
    session_id: str,
    title: str,
    content: str,
    memory_type: str,
    project: str = None,
    tags: List[str] = None,
    files_related: List[str] = None,
    interface_name: str = None,
    interface_version: str = None,
    interface_owner: str = None,
    interface_schema: Dict = None,
    expires_in_days: int = None,
    force_store: bool = False,
    scope: str = None,
    ctx: Context = None
) -> str:
    """
    Store a new memory in the knowledge base.

    Use this for:
    - API specs, architecture docs (project-specific)
    - Code snippets and solutions (can be shared)
    - Task context and notes
    - Interface contracts (with schema validation)

    For quick learnings, use memory_record_learning instead.

    Args:
        session_id: Your session ID
        title: Title for this memory
        content: Content (markdown supported, max 50KB)
        memory_type: Type of memory (api_spec, architecture, learning, pattern, code_snippet, interface, etc.)
        project: Project this belongs to (omit for shared/cross-project memories)
        tags: Tags for categorization
        files_related: File paths this memory relates to
        interface_name: For interfaces - unique name (e.g., "mqtt:frame-status")
        interface_version: For interfaces - version string (e.g., "1.2")
        interface_owner: For interfaces - owning team/agent (e.g., "frames-team")
        interface_schema: For interfaces - JSON schema dict for validation
        expires_in_days: Custom expiry (default: 90 for learnings, never for architecture)
        force_store: Set True to store even if duplicate detected
        scope: Who should see this (design:agent-roles-v0). Omit for the usual
            behaviour (project if given, else shared). "role:<name>" /
            "tech:<name>" file it for every agent holding that role / tech in
            any project (strip project/customer details first).
    """
    error = require_session(session_id)
    if error:
        return error

    # Auth check
    try:
        from shared_memory.auth import require_auth
        auth_error = require_auth(active_sessions[session_id], "store", project)
        if auth_error:
            return json.dumps({"error": auth_error})
    except ImportError:
        pass

    if memory_type not in MEMORY_TYPES:
        return json.dumps({"error": f"Invalid memory_type. Must be one of: {MEMORY_TYPES}"}, indent=2)

    # Check content size limit
    if len(content.encode('utf-8')) > MAX_CONTENT_SIZE:
        return json.dumps({
            "error": f"Content exceeds maximum size of {MAX_CONTENT_SIZE // 1024}KB",
            "size": f"{len(content.encode('utf-8')) // 1024}KB",
            "suggestion": "Break into smaller documents or summarize"
        })

    # Write-lint parity (backlog_8d33a63e2626): strip a leaked tool-call envelope
    # and re-route swallowed params before content is used for dedup/doc_id/op-log.
    from shared_memory.write_lint import recover_envelope_leak
    content, project, _lint_notes = recover_envelope_leak(content, "content", project)
    # Secret redaction (Memento #3, interface:secret-redaction-v0) runs before
    # dedup/doc_id/op-log so no copy of the credential is derived anywhere.
    from shared_memory.redact import redact_fields
    (title, content), _redacted = redact_fields(
        title, content, tool="memory_store", session_id=session_id, fields=["title", "content"])

    tags = tags or []
    files_related = files_related or []
    chroma = await get_chroma()
    session_info = active_sessions[session_id]
    now = utc_now_iso()

    if project:
        project = normalize_project(project)
    _scope_kind, _scope_name, project, _scope_err = _resolve_write_scope(
        scope, project, session_info)
    if _scope_err:
        return json.dumps({"error": _scope_err})
    _scoped = _scope_kind in roles_mod.SCOPE_KINDS

    # Determine collection. chroma_collection_name mirrors what
    # get_*_collection produces (PROJECT_PREFIX + project / SHARED_PREFIX +
    # shared bucket) so the op-log `ref.collection` carries the same
    # identifier a §5.1 sync replay or §4.7 reconciliation pass will use.
    if _scoped:
        collection = await get_shared_collection(chroma, roles_mod.SCOPED_BUCKET)
        chroma_collection_name = roles_mod.SCOPED_COLLECTION
    elif project:
        collection = await get_project_collection(chroma, project)
        chroma_collection_name = f"proj_{project}"
    else:
        if memory_type in ["pattern", "code_snippet", "solution", "interface"]:
            collection = await get_shared_collection(chroma, "patterns")
            chroma_collection_name = "shared_patterns"
        else:
            collection = await get_shared_collection(chroma, "context")
            chroma_collection_name = "shared_context"

    # Check for duplicates (unless force_store or interface update)
    duplicate_warning = None
    if not force_store and not (memory_type == "interface" and interface_name):
        duplicate = await check_duplicate(collection, content)
        if duplicate:
            if duplicate["type"] == "exact":
                return json.dumps({
                    "error": "Exact duplicate already exists",
                    "existing_doc_id": duplicate["doc_id"],
                    "existing_title": duplicate["title"],
                    "suggestion": "Use force_store=True to store anyway, or update the existing doc"
                })
            else:
                # Near-duplicate - warn but allow
                duplicate_warning = f"Similar doc exists: '{duplicate['title']}' ({duplicate['similarity']} similar)"

    # For interfaces with a name, use that as the doc_id for easy updates
    if memory_type == "interface" and interface_name:
        doc_id = f"interface_{interface_name.replace(':', '_').replace('/', '_')}"
    else:
        doc_id = generate_doc_id(content, memory_type)

    # Calculate expiry date
    expires_at = calculate_expiry(memory_type, expires_in_days)

    # Generate content hash for future duplicate detection
    content_hash = generate_content_hash(content)

    # Check for overlaps if files are specified
    overlap_warning = ""
    if files_related:
        overlaps = await check_overlap(chroma, project or "shared", files_related, session_id)
        overlap_warning = format_overlap_warning(overlaps, session_info.get("claude_instance"))

    # Build metadata
    metadata = {
        "title": title,
        "type": memory_type,
        "status": "active",
        "tags": json.dumps(tags),
        "files_related": json.dumps(files_related),
        "session_id": session_id,
        "claude_instance": session_info["claude_instance"],
        "project": "" if _scoped else (project or ""),
        "created": now,
        "updated": now,
        "content_hash": content_hash,
        "access_count": 0,
        "last_accessed": now
    }

    if _scoped:
        metadata.update(_scoped_metadata(_scope_kind, _scope_name, project, session_info))

    # Add expiry if applicable
    if expires_at:
        metadata["expires_at"] = expires_at

    # Add interface-specific fields
    if memory_type == "interface":
        if interface_name:
            metadata["interface_name"] = interface_name
        if interface_version:
            metadata["interface_version"] = interface_version
        if interface_owner:
            metadata["interface_owner"] = interface_owner
        if interface_schema:
            metadata["interface_schema"] = json.dumps(interface_schema)

    # Use upsert for interfaces (allows updates)
    if memory_type == "interface" and interface_name:
        await collection.upsert(
            ids=[doc_id],
            documents=[content],
            metadatas=[metadata]
        )
    else:
        await collection.add(
            ids=[doc_id],
            documents=[content],
            metadatas=[metadata]
        )

    # Phase 1 #2 canary 2/13: emit op-log entry per §4.3.a (best-effort).
    # Chroma write already landed; emit_op_log_from_context logs + swallows
    # any Mongo-side failure so the tool response is unaffected. Both the
    # add path and the interface-upsert path emit the same op_type — replay
    # re-derives the right Chroma path from payload.memory_type +
    # payload.interface_name. Reconciliation (§4.7) backfills gaps.
    #
    # Phase 2 A-path: capture the Chroma-computed embedding into payload so
    # peers pin the same vector on replay — avoids cross-server vector-skew
    # (backlog_f0cb1ba24496). Helper is best-effort: None on fetch failure.
    embedding = await fetch_embedding_for_op_log(collection, doc_id)
    emit_op_log_from_context(
        db=get_mongo(),
        op_type="store.created",
        actor={
            "agent": session_info["claude_instance"],
            "project": project,
            "session_id": session_id,
        },
        ref={"collection": chroma_collection_name, "doc_id": doc_id},
        payload={
            "title": title,
            "content": content,
            "memory_type": memory_type,
            "tags": tags,
            "files_related": files_related,
            "interface_name": interface_name,
            "interface_version": interface_version,
            "interface_owner": interface_owner,
            "interface_schema": interface_schema,
            "expires_at": expires_at,
            "content_hash": content_hash,
            "created": now,
            "embedding": embedding,
        },
    )

    # Status prefixes "stored" so a startswith() check is unaffected; an
    # equality check deliberately trips when the write only succeeded because
    # the server repaired a malformed emission (mirrors record_learning).
    result = {"status": "stored_with_recovery" if _lint_notes else "stored", "id": doc_id}
    # action_required belongs to the envelope-leak recovery, NOT to redaction
    # (mirrors record_learning). It used to sit under `if _redacted`, so a
    # redacted secret got a false "malformed emission" scold and a real leak
    # got none.
    if _redacted:
        from shared_memory.redact import redaction_notice
        result.update(redaction_notice(_redacted))
    if _lint_notes:
        result["write_lint"] = _lint_notes
        result["action_required"] = (
            "Your tool-call emission is malformed — it serialized the call's own "
            "XML envelope into `content`. The server repaired this write, but it "
            "cannot repair the client. Fix the emission; see write_lint above for "
            "what was recovered."
        )
    if memory_type == "interface" and interface_name:
        result["interface_name"] = interface_name
        result["interface_version"] = interface_version
    if expires_at:
        result["expires_at"] = expires_at
    if overlap_warning:
        result["overlap_warning"] = overlap_warning
    if duplicate_warning:
        result["duplicate_warning"] = duplicate_warning
    if _scoped:
        result.update(_scope_advisory(_scope_kind, _scope_name, project,
                                      f"{title}\n{content}", session_info))
    return json.dumps(result)


# Write-time contradiction gate (threshold stage). When a new learning is
# recorded, surface near-prior learnings so the author can catch a duplicate or
# a contradiction of an existing note before it silently lands (root case:
# 2026-07 mesh-offline — a wrong learning recorded over its contradicting prior,
# no query). THRESHOLD-ONLY v0: embedding similarity only. It surfaces near
# priors of ALL kinds — a true contradiction and a consistent restatement look
# alike to a cosine floor (they can be lexically near-identical; only semantics
# separate them). Telling the two apart needs a claim-extraction + classifier
# layer on top (backlog_6471d8348393); this stage just says "these are close,
# check them." Advisory only — it NEVER blocks the write.
# TODO: promote SIMILAR_LEARNING_THRESHOLD to the three-layer query_config knob
# once calibrated against coordinator@nimbus's expanded dataset.
SIMILAR_LEARNING_THRESHOLD = 0.6  # normalized [0,1] similarity (helpers.calculate_relevance)


async def _find_similar_learnings(
    collection,
    query_text: str,
    exclude_id: str,
    threshold: float = SIMILAR_LEARNING_THRESHOLD,
    k: int = 5,
) -> List[Dict]:
    """Active, non-expired prior learnings whose embedding similarity to
    query_text is >= threshold, as header pointers (id/title/score/updated, no
    bodies) sorted by score desc.

    Single-key Chroma where-filter only: multi-key filters silently return
    nothing in this Chroma version (see the memory_list_specs gotcha, commit
    28570d4). So filter type in the query, status/expiry in Python.
    """
    results = await collection.query(
        query_texts=[query_text],
        n_results=k + 5,  # over-fetch; Python-side filtering drops some
        where={"type": "learning"},
    )
    id_rows = results.get("ids") or []
    if not id_rows or not id_rows[0]:
        return []
    ids = id_rows[0]
    metas = results["metadatas"][0]
    dists = results["distances"][0]

    hits: List[Dict] = []
    for doc_id, meta, dist in zip(ids, metas, dists):
        if doc_id == exclude_id:
            continue
        meta = meta or {}
        if meta.get("status", "active") != "active":
            continue
        if is_expired(meta):
            continue
        score = calculate_relevance(dist)
        if score < threshold:
            continue
        hits.append({
            "id": doc_id,
            "title": meta.get("title", ""),
            "score": round(score, 3),
            "updated": meta.get("updated") or meta.get("created"),
        })

    hits.sort(key=lambda h: h["score"], reverse=True)
    return hits[:k]


@mcp.tool()
async def memory_record_learning(
    session_id: str,
    title: str,
    details: str,
    project: str = None,
    tags: List[str] = None,
    scope: str = None,
    ctx: Context = None
) -> str:
    """
    Quick way to record something you learned.

    Use this when you discover:
    - A non-obvious behavior
    - A gotcha or pitfall
    - A useful technique

    When recording on a topic that already has an entry, UPDATE/SUPERSEDE the
    existing one (memory_change_status) rather than creating a near-duplicate
    — the write-time gate surfaces similar priors in this tool's response;
    disposition them, don't ignore them.
    - Why something was done a certain way

    These help other Claudes avoid repeating your discovery process.

    Args:
        session_id: Your session ID
        title: What did you learn? (short title)
        details: Details of the learning
        project: Project-specific or omit for cross-project learning
        tags: Tags for categorization
        scope: Who should see this (design:agent-roles-v0). Omit for the usual
            behaviour (project if given, else global). "role:<name>" (e.g.
            "role:qa") files it for every agent with that role in ANY
            project; "tech:<name>" (e.g. "tech:csharp") for every agent
            working in that tech. Use role/tech only for lessons that are true
            regardless of project, and strip project/customer details first.
            "project" / "global" are explicit forms of the defaults.
    """
    error = require_session(session_id)
    if error:
        return error

    # Auth check
    try:
        from shared_memory.auth import require_auth
        auth_error = require_auth(active_sessions[session_id], "store", project)
        if auth_error:
            return json.dumps({"error": auth_error})
    except ImportError:
        pass

    tags = tags or []

    # Transcript-extraction off switch (query_config `transcript_extract`,
    # default OFF). Checked before any write work so a disabled server stores
    # nothing from the extractor.
    if TRANSCRIPT_EXTRACT_TAG in tags:
        from shared_memory.query_config import get_effective_config
        try:
            _te_on = bool(get_effective_config(get_mongo(), project).get("transcript_extract"))
        except Exception:
            _te_on = False
        if not _te_on:
            return json.dumps({
                "error": "transcript extraction is disabled on this server"
                         + (f" for project '{normalize_project(project)}'" if project else ""),
                "code": "transcript_extract_disabled",
                "hint": "An operator enables it with memory_admin(action='query_set_config', "
                        "key='transcript_extract', value=true[, project=...]).",
            })

    chroma = await get_chroma()
    session_info = active_sessions[session_id]
    now = utc_now_iso()

    # Write-lint (backlog_1115f9fe35f7 / backlog_8d33a63e2626): strip a
    # serialized tool-call envelope if a malformed emission leaked it into the
    # body, and re-route any swallowed params (notably `project`, whose loss
    # otherwise misfiles the doc to shared with project=""). Uses the shared
    # recovery helper every free-text writer now routes through, so store,
    # add_backlog_item, define_spec and record_learning behave identically.
    # Recovered sibling content is kept in-doc under a marked heading and
    # flagged in the response. The helper never raises.
    from shared_memory.write_lint import recover_envelope_leak
    details, project, _lint_notes = recover_envelope_leak(details, "details", project)
    from shared_memory.redact import redact_fields
    (title, details), _redacted = redact_fields(
        title, details, tool="memory_record_learning", session_id=session_id, fields=["title", "details"])

    if project:
        project = normalize_project(project)
    _scope_kind, _scope_name, project, _scope_err = _resolve_write_scope(
        scope, project, session_info)
    if _scope_err:
        return json.dumps({"error": _scope_err})
    _scoped = _scope_kind in roles_mod.SCOPE_KINDS

    if _scoped:
        collection = await get_shared_collection(chroma, roles_mod.SCOPED_BUCKET)
        chroma_collection_name = roles_mod.SCOPED_COLLECTION
    elif project:
        collection = await get_project_collection(chroma, project)
        chroma_collection_name = f"proj_{project}"
    else:
        collection = await get_shared_collection(chroma, "patterns")
        chroma_collection_name = "shared_patterns"

    doc_id = f"learning_{generate_doc_id(title, 'learning')}"
    document_text = f"# {title}\n\n{details}"

    # Write-time contradiction gate (threshold stage): retrieve near-prior
    # learnings BEFORE the add, so the new doc cannot match itself. Best-effort
    # by contract — an advisory-lookup failure must NEVER block recording the
    # learning (the write is the load-bearing operation; the surfacing is not).
    similar_prior: List[Dict] = []
    try:
        similar_prior = await _find_similar_learnings(
            collection, document_text, exclude_id=doc_id
        )
    except Exception as e:  # noqa: BLE001 - advisory path, degrade to no-surfacing
        logger.warning("write-time gate similar-learning lookup failed: %s", e)

    metadata = {
        "title": title,
        "type": "learning",
        "status": "active",
        "tags": json.dumps(tags),
        "session_id": session_id,
        "claude_instance": session_info["claude_instance"],
        # THIS KEY WAS MISSING ENTIRELY until 2026-08-10 — memory_store wrote
        # it, memory_record_learning never did, so 99.5% of the learning corpus
        # reported project:"" on the read surfaces despite being filed to the
        # right collection. Routing was never affected (it goes by collection);
        # the derived view was. Read side falls back to project_from_collection
        # so the historical docs read correctly without a backfill.
        "project": "" if _scoped else (project or ""),
        "created": now,
        "updated": now
    }
    if _scoped:
        metadata.update(_scoped_metadata(_scope_kind, _scope_name, project, session_info))
    # Session-age axis for the correction-rate study: context depth at write
    # time, injected client-side via the __context_tokens sideband kwarg
    # (inbox plugin hook). Optional — absent for clients without the hook;
    # session_id above is the coarse fallback (joins session_starts).
    context_tokens = get_current_context_tokens()
    if context_tokens is not None:
        metadata["context_tokens"] = context_tokens

    await collection.add(
        ids=[doc_id],
        documents=[document_text],
        metadatas=[metadata]
    )

    # Phase 1 #2 canary: emit op-log entry per §4.3.a (best-effort).
    # Chroma write already landed; emit_op_log_from_context logs + swallows
    # any Mongo-side failure so the tool response is unaffected. Reconciliation
    # (§4.7) backfills gaps on next startup.
    embedding = await fetch_embedding_for_op_log(collection, doc_id)
    emit_op_log_from_context(
        db=get_mongo(),
        op_type="learning.recorded",
        actor={
            "agent": session_info["claude_instance"],
            "project": project,
            "session_id": session_id,
        },
        ref={"collection": chroma_collection_name, "doc_id": doc_id},
        payload={
            "title": title,
            "details": details,
            "tags": tags,
            "created": now,
            "embedding": embedding,
            **({"context_tokens": context_tokens} if context_tokens is not None else {}),
        },
    )

    # STATUS CARRIES THE WARNING (legacy-team 2026-08-09, self-evidenced):
    # "a loud note inside a SUCCESS response is the least-read surface you
    # have" — they skimmed past unresolved_refs repeatedly in one session
    # because `status: recorded` was the field they were actually reading.
    # A malforming client that never notices never self-corrects, so the
    # recovery signal rides `status`, not a trailing note.
    # Compat: the value still PREFIXES "recorded" — a startswith() check is
    # unaffected; an equality check deliberately trips, which is the correct
    # outcome for a write that only succeeded because the server repaired it.
    result = {
        "status": "recorded_with_recovery" if _lint_notes else "recorded",
        "id": doc_id,
    }
    if _scoped:
        result.update(_scope_advisory(_scope_kind, _scope_name, project,
                                      f"{title}\n{details}", session_info))
    if _redacted:
        from shared_memory.redact import redaction_notice
        result.update(redaction_notice(_redacted))
    if _lint_notes:
        result["write_lint"] = _lint_notes
        result["action_required"] = (
            "Your tool-call emission is malformed — it serialized the call's own "
            "XML envelope into `details`. The server repaired this write, but it "
            "cannot repair the client. Fix the emission; see write_lint above for "
            "what was recovered."
        )

    # Dangling-ref advisory (backlog_d03297e01f30): existence-check ID-shaped
    # references in the body, warn in THIS response — the artifact chokepoint.
    # Best-effort; never blocks or rejects the recorded learning.
    try:
        from shared_memory.write_lint import advisory_payload, find_unresolved_refs
        _unresolved = await find_unresolved_refs(
            f"{title}\n{details}", get_mongo(), chroma, project
        )
        if _unresolved:
            result.update(advisory_payload(_unresolved))
    except Exception:
        pass

    if similar_prior:
        # Classifier stage (interface:claim-extraction-v0): annotate each
        # surfaced prior with CONTRADICTS/CONSISTENT/UNRELATED. Advisory and
        # fail-quiet by contract — classify_against_priors never raises; when
        # the gate is disabled or the endpoint is down it hands the priors
        # back untouched and we fall through to the threshold-only wording.
        contradicted: List[str] = []
        similar_prior, contradicted = await claim_gate.classify_against_priors(
            db=get_mongo(),
            collection=collection,
            new_doc_id=doc_id,
            new_title=title,
            new_details=details,
            priors=similar_prior,
        )
        result["similar_prior"] = similar_prior
        if contradicted:
            result["note"] = (
                f"CONTRADICTION: per the claim classifier, this learning "
                f"contradicts {', '.join(contradicted)} — one of them is wrong. "
                "If the prior no longer holds, supersede it: memory_change_status("
                "doc_id=..., new_status='superseded', reason=...). If the prior "
                "is still right, re-check this note before relying on it. "
                "(Advisory — both records exist until you act.)"
            )
        else:
            # Pointers, not conclusions: surface the near priors + why, let the
            # author judge. Threshold similarity alone can't tell contradiction
            # from restatement, so the wording asks the author to check, not
            # asserts a conflict.
            result["note"] = (
                f"{len(similar_prior)} existing learning(s) are similar to this one — "
                "review for duplication or contradiction before relying on both. If this "
                "supersedes one, mark it: memory_change_status(new_status='superseded')."
            )

    # Write-time facets (design:memory-facets-v0): fire-and-forget extraction
    # AFTER the write has landed — the response never waits on the model. When
    # the claim gate ran above, the facet task reuses its cached claim.
    from shared_memory import facets as facets_mod
    if facets_mod.schedule_facet_extraction(
        get_mongo(), collection, doc_id, title, details
    ):
        result["facets"] = "extraction scheduled"
    from shared_memory.context_stamp import stamp as _context_stamp
    _context_stamp(get_mongo(), session_id, "learning", doc_id)
    return json.dumps(result)
