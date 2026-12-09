"""Query and retrieval tools - search knowledge base, get documents."""

import json
import logging
from datetime import timedelta
from typing import List

from mcp.server.fastmcp import Context

from shared_memory import chunk_index, query_config, rerank
from shared_memory import roles as roles_mod
from shared_memory.app import mcp
from shared_memory.auth import collection_allowed, project_allowed, scoped_projects
from shared_memory.clients import get_chroma, get_mongo
from shared_memory.config import OVERLAP_WINDOW_HOURS, PROJECT_PREFIX, SHARED_PREFIX
from shared_memory.decay import STALE_BELOW, is_unreviewed_extract
from shared_memory.helpers import (
    cleanup_stale_signals,
    embed_query_once,
    format_age,
    format_staleness_warning,
    format_status_warning,
    get_project_collection,
    get_shared_collection,
    is_expired,
    normalize_project,
    parse_timestamp,
    project_from_collection,
    query_kwargs,
    require_session,
    update_access_stats,
    utc_now,
    utc_now_iso,
)
from shared_memory.state import active_sessions, active_signals
from shared_memory.versioning import version_labels

log = logging.getLogger(__name__)

# Relevance threshold - results below this are excluded
# Chroma L2 distance: 0 = identical, 1 = quite different, 2+ = very different
# We convert to similarity: 1 - (dist/2) gives 0-1 range
MIN_RELEVANCE_THRESHOLD = 0.3  # 30% minimum relevance


def calculate_relevance(distance: float) -> float:
    """Convert Chroma L2 distance to 0-1 relevance score.

    L2 distances typically range 0-2 for normalized embeddings.
    We clamp and convert to similarity percentage.
    """
    # Clamp distance to reasonable range
    dist = max(0, min(distance, 2.0))
    # Convert to similarity (0-1 range)
    return 1 - (dist / 2)


@mcp.tool()
async def memory_query(
    session_id: str,
    query: str,
    project: str = None,
    memory_types: List[str] = None,
    include_inactive: bool = False,
    include_shared: bool = True,
    updated_within_days: int = None,
    expand: bool = None,
    expand_top: int = None,
    snippet_length: int = None,
    limit: int = 3,
    ctx: Context = None
) -> str:
    """
    Search the knowledge base for relevant information.

    Use this BEFORE implementing something to check:
    - Has this been done before?
    - Are there known patterns or gotchas?
    - What decisions were made about this area?

    FRESHNESS DISCIPLINE (relocated from session guidelines): results rank by
    text relevance, NOT recency — check the age field on every result; prefer
    newer when several cover one topic; verify anything older than ~30 days
    against reality before acting on it (results carry staleness warnings).
    Handoffs older than 14 days are noise — flag them for archival. If a
    result is wrong or outdated and it's yours (or a simple factual fix),
    memory_change_status(new_status="superseded") + record the correction; if
    it's another agent's spec/decision, message their project coordinator
    rather than leaving it for the next reader.

    Args:
        session_id: Your session ID
        query: Natural language query
        project: Project to search (omit to search shared memories only)
        memory_types: Filter by types (api_spec, architecture, learning, pattern, etc.)
        include_inactive: Include deprecated/superseded/archived documents
        include_shared: Search shared patterns/context (default True, set False for project-only)
        updated_within_days: Only return hits whose `updated` (or `created` fallback)
            timestamp is within the last N days. Omit (default None) to disable
            the recency filter. Server-side filter — cheaper than load-then-filter.
        expand: When True, results include full `content`. When False, results
            include a `snippet` (first `snippet_length` chars) instead — much
            smaller payload for triage-style queries. Omit (default None) to
            use the per-project / server default (server default ships True
            so existing callers see no change). Caller-supplied value always
            wins over config.
        expand_top: If >0, the top-N results get full `content` even when
            `expand=False`; the rest get snippets. Lets callers say "real
            content for the most relevant 1-3, previews for the rest."
            Omit (default None) to use the configured default (0 = off).
        snippet_length: Max chars in the preview snippet when expand=False.
            Omit (default None) to use the configured default (200).
        limit: Maximum number of results (1-10, default 3)
    """
    error = require_session(session_id)
    if error:
        return error

    if updated_within_days is not None and updated_within_days < 1:
        return json.dumps({"error": "updated_within_days must be >= 1"})

    chroma = await get_chroma()
    active_sessions[session_id]["last_activity"] = utc_now_iso()

    if project:
        project = normalize_project(project)

    # Resolve expand / expand_top / snippet_length from caller args, falling
    # back to per-project then server-default config. backlog_6d5aa1a2849f.
    _qcfg = query_config.get_effective_config(get_mongo(), project)
    if expand is None:
        expand = bool(_qcfg["default_expand"])
    if expand_top is None:
        expand_top = int(_qcfg["default_expand_top"])
    if snippet_length is None:
        snippet_length = int(_qcfg["default_snippet_length"])
    if expand_top < 0:
        expand_top = 0
    if snippet_length < 50:
        snippet_length = 50

    recency_cutoff = None
    if updated_within_days is not None:
        recency_cutoff = utc_now() - timedelta(days=int(updated_within_days))

    results = []
    # A failed collection scan used to look exactly like a miss (bare
    # `except: pass`). Failures are now logged and returned as `scan_errors`.
    scan_errors = []
    rerank_dropped = 0

    def _scan_failed(where: str, e: Exception) -> None:
        log.warning("memory_query: %s scan failed: %s: %s", where, type(e).__name__, e)
        scan_errors.append(f"{where}: {type(e).__name__}: {str(e)[:200]}")

    # Build where filter
    where_filter = {}
    if not include_inactive:
        where_filter["status"] = "active"
    if memory_types:
        where_filter["type"] = {"$in": memory_types}

    # Chroma accepts ONE top-level operator per where; status + type together
    # must be wrapped in $and or every scan errors ("Expected where to have
    # exactly one operator") and memory_types queries return nothing.
    if len(where_filter) > 1:
        where_clause = {"$and": [{k: v} for k, v in where_filter.items()]}
    else:
        where_clause = where_filter or None

    # ── ONE embedding for the whole request (backlog_c5dba6d13707) ──
    # This used to embed `query` once PER COLLECTION — project + shared
    # patterns + shared context — at ~96-138 ms each, on the event loop.
    # See embed_query_once() for why that serialised the whole server.
    # _qvec stays None until the first collection is in hand (the embedding
    # function lives on the collection object); every later scan reuses it.
    _qvec = None

    # Chunked arctic2 lane (interface:chunk-index-v0), per-project flag, default
    # OFF. Fails open per collection: _vscan falls back to the MiniLM query when
    # the lane is unusable. Its scores are chunk cosine — own floor.
    _cvec = await chunk_index.embed_query(query) if chunk_index.enabled_for(_qcfg) else None
    _chunk_min = float(_qcfg.get("chunk_min_relevance", MIN_RELEVANCE_THRESHOLD))

    # Cross-encoder rerank (interface:rerank-v0), per-project flag, default OFF.
    # On: each scan returns a wider pool with NO similarity floor and no
    # access-stat bumps; the rerank step below selects (or, if the service is
    # down, re-applies today's floors and per-collection caps).
    _rr = rerank.enabled_for(_qcfg)

    async def _vscan(col, n, where=None):
        """(results, chunked): chunk lane when usable, else the MiniLM query."""
        where = where_clause if where is None else where
        if _cvec is not None:
            got = await chunk_index.scan(col, _cvec, n, where)
            if got is not None:
                return got, True
        return await col.query(**query_kwargs(query, _qvec), n_results=n, where=where), False

    # Role/tech-scoped records (design:agent-roles-v0 §6): searched only for
    # the scope keys this session declared; nobody else ever sees them.
    _sinfo = active_sessions[session_id]
    _scope_keys = roles_mod.scope_keys(_sinfo.get("roles") or [], _sinfo.get("tech") or [])
    _scoped_where = None
    if _scope_keys:
        _conds = [{k: v} for k, v in where_filter.items()]
        _conds.append({"scope_key": {"$in": _scope_keys}})
        _scoped_where = {"$and": _conds} if len(_conds) > 1 else _conds[0]

    # Search project collection if specified
    if project:
        try:
            proj_collection = await get_project_collection(chroma, project)
            _qvec = await embed_query_once(proj_collection, query)
            proj_results, _chunked = await _vscan(
                proj_collection, rerank.pool_size(limit) if _rr else limit)
            _proj_min = _chunk_min if _chunked else MIN_RELEVANCE_THRESHOLD

            if proj_results["documents"] and proj_results["documents"][0]:
                for i, (doc, meta, dist) in enumerate(zip(
                    proj_results["documents"][0],
                    proj_results["metadatas"][0],
                    proj_results["distances"][0]
                )):
                    # Skip expired documents
                    if is_expired(meta):
                        continue

                    # Calculate relevance and skip if below threshold
                    relevance = calculate_relevance(dist)
                    if relevance < _proj_min and not _rr:
                        continue

                    # Recency filter (optional)
                    if recency_cutoff is not None:
                        ts = parse_timestamp(meta.get("updated") or meta.get("created"))
                        if ts is None or ts < recency_cutoff:
                            continue

                    status = meta.get("status", "active")
                    doc_id = proj_results["ids"][0][i] if proj_results["ids"] else None

                    staleness = format_staleness_warning(meta)
                    warning = format_status_warning(status, meta.get("superseded_by"))
                    if staleness:
                        warning = (warning + " " + staleness).strip() if warning else staleness

                    results.append({
                        "source": f"project:{project}",
                        "id": doc_id or meta.get("id", "unknown"),
                        "title": meta.get("title", "Untitled"),
                        "type": meta.get("type"),
                        "status": status,
                        "relevance": f"{relevance:.0%}",
                        "created": meta.get("created", ""),
                        "updated": meta.get("updated", ""),
                        "age": format_age(meta.get("updated") or meta.get("created")),
                        "content": doc,
                        "access_count": meta.get("access_count", 0),
                        # Creation identity (ratified authored_by v1.1.0,
                        # msg_96c9f7fc73ee): the claude_instance stamped at
                        # record_learning/store time, never rewritten by any
                        # update path. None when the doc predates identity
                        # capture — consumers fail open on null.
                        "authored_by": meta.get("claude_instance"),
                        "verification": meta.get("verification") or "unreviewed",
                        "warning": warning if warning else None,
                        **version_labels(meta.get("tags")),
                    })
                    if _rr:
                        results[-1].update(_sim=relevance, _min=_proj_min, _cap_key="project",
                                           _text=rerank.doc_text(meta.get("title", ""), doc),
                                           _col=proj_collection)

                    # Track access (fire-and-forget); rerank mode counts only the served rows
                    if doc_id and not _rr:
                        await update_access_stats(proj_collection, doc_id)

            # Exact identifier hits (lexical.py) — kept even below the
            # relevance threshold, flagged match="exact", capped by config.
            try:
                _lex_max = int(_qcfg.get("lexical_max", 0))
            except Exception:
                _lex_max = 0
            if _lex_max > 0 and _qvec is not None:
                from shared_memory.lexical import lexical_scan
                for h in await lexical_scan(proj_collection, query, _qvec, where_clause,
                                            min(_lex_max, limit),
                                            exclude_ids={r["id"] for r in results}):
                    meta = h["meta"]
                    if is_expired(meta):
                        continue
                    if recency_cutoff is not None:
                        ts = parse_timestamp(meta.get("updated") or meta.get("created"))
                        if ts is None or ts < recency_cutoff:
                            continue
                    status = meta.get("status", "active")
                    staleness = format_staleness_warning(meta)
                    warning = format_status_warning(status, meta.get("superseded_by"))
                    if staleness:
                        warning = (warning + " " + staleness).strip() if warning else staleness
                    results.append({
                        "source": f"project:{project}",
                        "id": h["id"],
                        "title": meta.get("title", "Untitled"),
                        "type": meta.get("type"),
                        "status": status,
                        "relevance": f"{calculate_relevance(h['dist']):.0%}",
                        "match": "exact",
                        "created": meta.get("created", ""),
                        "updated": meta.get("updated", ""),
                        "age": format_age(meta.get("updated") or meta.get("created")),
                        "content": h["doc"],
                        "access_count": meta.get("access_count", 0),
                        "authored_by": meta.get("claude_instance"),
                        "verification": meta.get("verification") or "unreviewed",
                        "warning": warning if warning else None,
                        **version_labels(meta.get("tags")),
                    })
                    await update_access_stats(proj_collection, h["id"])
        except Exception as e:  # noqa: BLE001
            _scan_failed(f"project:{project}", e)

    # Search shared collections only if requested and with higher threshold
    if include_shared:
        # Shared results need higher relevance to be included (reduces noise)
        shared_threshold = MIN_RELEVANCE_THRESHOLD + 0.1  # 40% for shared

        _buckets = ["patterns", "context"] + ([roles_mod.SCOPED_BUCKET] if _scope_keys else [])
        for shared_name in _buckets:
            _is_scoped = shared_name == roles_mod.SCOPED_BUCKET
            try:
                shared = await get_shared_collection(chroma, shared_name)
                if _qvec is None:
                    # No project scan happened, so this is the first collection
                    # we hold — embed here and the second shared scan reuses it.
                    _qvec = await embed_query_once(shared, query)
                # Max 2 from each shared collection
                shared_results, _chunked = await _vscan(
                    shared, rerank.POOL_SHARED if _rr else min(2, limit),
                    _scoped_where if _is_scoped else None)
                _shared_min = (_chunk_min + 0.1) if _chunked else shared_threshold

                if shared_results["documents"] and shared_results["documents"][0]:
                    for i, (doc, meta, dist) in enumerate(zip(
                        shared_results["documents"][0],
                        shared_results["metadatas"][0],
                        shared_results["distances"][0]
                    )):
                        # Skip expired documents
                        if is_expired(meta):
                            continue

                        # Calculate relevance and skip if below threshold
                        relevance = calculate_relevance(dist)
                        if relevance < _shared_min and not _rr:
                            continue

                        # Recency filter (optional)
                        if recency_cutoff is not None:
                            ts = parse_timestamp(meta.get("updated") or meta.get("created"))
                            if ts is None or ts < recency_cutoff:
                                continue

                        doc_id = shared_results["ids"][0][i] if shared_results["ids"] else None

                        staleness = format_staleness_warning(meta)

                        results.append({
                            "source": (meta.get("scope_key") or f"shared:{shared_name}")
                                      if _is_scoped else f"shared:{shared_name}",
                            "id": doc_id,
                            "title": meta.get("title", "Untitled"),
                            "type": meta.get("type"),
                            "relevance": f"{relevance:.0%}",
                            "created": meta.get("created", ""),
                            "updated": meta.get("updated", ""),
                            "age": format_age(meta.get("updated") or meta.get("created")),
                            "content": doc[:500] + "..." if len(doc) > 500 else doc,
                            "access_count": meta.get("access_count", 0),
                            "authored_by": meta.get("claude_instance"),
                            "verification": meta.get("verification") or "unreviewed",
                            "warning": staleness if staleness else None,
                            **version_labels(meta.get("tags")),
                        })
                        if _is_scoped and meta.get("origin_project"):
                            results[-1]["origin_project"] = meta["origin_project"]
                        if _rr:
                            results[-1].update(_sim=relevance, _min=_shared_min, _cap_key=shared_name,
                                               _text=rerank.doc_text(meta.get("title", ""), doc),
                                               _col=shared)

                        # Track access (fire-and-forget); rerank mode counts only the served rows
                        if doc_id and not _rr:
                            await update_access_stats(shared, doc_id)
            except Exception as e:  # noqa: BLE001
                _scan_failed(f"shared:{shared_name}", e)

    # Verification (interface:verification-state-v0): rejected docs leave
    # normal search like archived ones do; include_inactive shows them flagged.
    if include_inactive:
        for r in results:
            if r.get("verification") == "rejected":
                r["warning"] = ((r.get("warning") or "") + " REJECTED on verification: checked and found wrong.").strip()
    else:
        results = [r for r in results if r.get("verification") != "rejected"]

    if _rr and results:
        _pool = [r for r in results if r.get("match") != "exact"]
        _exact_rows = [r for r in results if r.get("match") == "exact"]
        _scores = await rerank.score(query, [r["_text"] for r in _pool])
        _caps = {"project": limit, "patterns": min(2, limit), "context": min(2, limit),
                 roles_mod.SCOPED_BUCKET: min(2, limit)}
        _kept = rerank.apply(_pool, _scores, float(_qcfg.get("rerank_min", 0.5)), _caps)
        if _scores is not None:
            rerank_dropped = len(_pool) - len(_kept)
        for r in _kept:
            if r.get("id") and r.get("_col") is not None:
                await update_access_stats(r["_col"], r["id"])
        results = _kept + _exact_rows
        rerank.strip_private(results)

    if not results:
        empty = {
            "query": query,
            "results": [],
            "message": "No matching memories found. This might be new territory - consider recording what you learn!"
        }
        if rerank_dropped:
            # The reranker scored every candidate under rerank_min. Terse
            # keyword/tag queries do this (learning_d3e133172b928694), so it is
            # NOT evidence that nothing exists.
            empty["rerank_dropped"] = rerank_dropped
            empty["message"] = (
                f"No results: {rerank_dropped} candidate(s) were found but the reranker scored all of them "
                f"below rerank_min. This does NOT mean nothing exists. Short keyword or tag queries score "
                f"near zero; rephrase as a full question.")
        if scan_errors:
            empty["scan_errors"] = scan_errors
            empty["message"] = "Search failed on some collections (see scan_errors); an empty result is not a miss."
        return json.dumps(empty, indent=2)

    # Shelf-life decay (interface:ranking-decay-v0), per-project flag, default
    # OFF. v2: a within-band tiebreak only, never a band change (decay.py). The
    # reported relevance stays raw and a decayed row carries `decay` so the
    # reader can see why it sank.
    if _qcfg.get("shelf_life_decay"):
        try:
            from shared_memory.decay import age_days_of, decay_factor
            from shared_memory.facets import get_facets_for_ids
            _shelf = get_facets_for_ids(
                get_mongo(), [r["id"] for r in results if str(r.get("id", "")).startswith("learning_")]
            )
            for r in results:
                f = decay_factor((_shelf.get(r.get("id")) or {}).get("shelf_life"),
                                 r.get("verification"),
                                 age_days_of(r.get("updated") or r.get("created")))
                if f < 1.0:
                    r["_decay"] = f
                    r["decay"] = round(f, 2)
        except Exception:
            pass

    # Tiered sort: group by relevance band, then sort by recency within each band.
    # This prevents old docs from outranking fresh ones on the same topic.
    def _sort_key(r):
        # Relevance band: >70% = 0 (best), 50-70% = 1, <50% = 2
        pct = int(r["relevance"].rstrip("%")) / 100
        band = 0 if pct > 0.70 else (1 if pct > 0.50 else 2)
        # Within band: verified first (interface:verification-state-v0),
        # unreviewed extractor rows last among the rest, then rows past their
        # half-life last (decay flag), then newest first. None of these lifts
        # or drops a doc across a band.
        if r.get("verification") == "verified":
            verified = 0
        elif is_unreviewed_extract(r.get("authored_by"), r.get("verification")):
            verified = 2
        else:
            verified = 1
        stale = 1 if r.get("_decay", 1.0) < STALE_BELOW else 0
        ts = parse_timestamp(r.get("updated") or r.get("created"))
        epoch = ts.timestamp() if ts else 0
        return (band, verified, stale, -epoch)

    results.sort(key=_sort_key)
    # Exact identifier hits keep their slots; the vector rows fill the rest.
    _exact = [r for r in results if r.get("match") == "exact"]
    if _exact:
        _rest = [r for r in results if r.get("match") != "exact"]
        results = _rest[:max(0, limit - len(_exact))] + _exact
        results.sort(key=_sort_key)
    results = results[:limit]
    for r in results:
        r.pop("_decay", None)

    # Eval-set seeding (recall_metrics.query_events; maintainer retrieval-eval harness, not shipped).
    try:
        from shared_memory.recall_metrics import log_query_event
        log_query_event(
            get_mongo(), project, active_sessions.get(session_id, {}).get("claude_instance"),
            query, [r["id"] for r in results],
            scores=[int(r["relevance"].rstrip("%")) / 100 for r in results],
            matches=[r.get("match") for r in results])
    except Exception:
        pass

    # ── Facets inline delivery (design:memory-facets-v0 §consumer) ──
    # Contract guarantee: when a result row's learning has facets, they ride
    # the row itself — consumers (sub's rater) must never need a per-candidate
    # get_by_id round-trip. Batched single find; absent rows stay absent (the
    # facets container is optional forever). Best-effort by design.
    try:
        from shared_memory.facets import get_facets_for_ids
        _facet_map = get_facets_for_ids(
            get_mongo(), [r["id"] for r in results if str(r.get("id", "")).startswith("learning_")]
        )
        for r in results:
            f = _facet_map.get(r.get("id"))
            if f:
                r["facets"] = f
    except Exception:
        pass

    # ── Modality shape flag (Tom-approved 2026-08-10) ──
    # A SHAPE flag, never a defect predictor: "the body declares a proposal or
    # a deployment state — open it" is true for every row it fires on, so it
    # cannot mis-fire. Derived from the content already on the row (same
    # title + first-300 window the 75-doc measurement used), so it needs no
    # stored field and covers the whole historical corpus. See facets.modality_shape.
    try:
        from shared_memory.facets import SHAPE_LABELS, modality_shape
        for r in results:
            if not str(r.get("id", "")).startswith("learning_"):
                continue
            shape = modality_shape(r.get("title", ""), r.get("content", ""))
            if shape:
                r["shape"] = shape
                r["shape_note"] = (
                    f"{SHAPE_LABELS[shape]}: this doc's body declares a proposal or an "
                    f"undeployed state. The extracted claim may render it as fact — "
                    f"open the body before acting."
                )
    except Exception:
        pass

    # ── Preview-mode trim (backlog_6d5aa1a2849f) ──
    # After sort+limit, decide per-position whether to ship full content or
    # just a snippet. Top-N hits get content when `expand_top > 0`; rest get
    # snippets when `expand=False`. When `expand=True` everyone gets content.
    for i, r in enumerate(results):
        full_content = r.get("content", "") or ""
        # Always provide a snippet for predictable shape, even when expanded.
        snippet = full_content[:snippet_length]
        if len(full_content) > snippet_length:
            snippet = snippet.rstrip() + "…"
        r["snippet"] = snippet
        give_content = bool(expand) or (expand_top > 0 and i < expand_top)
        if not give_content:
            r.pop("content", None)

    return json.dumps({
        "query": query,
        "result_count": len(results),
        "expand": bool(expand),
        "expand_top": int(expand_top),
        "snippet_length": int(snippet_length),
        "results": results,
        **({"scan_errors": scan_errors} if scan_errors else {}),
    }, indent=2)


@mcp.tool()
async def memory_get_by_id(
    session_id: str,
    doc_id: str,
    project: str = None,
    ctx: Context = None
) -> str:
    """
    Retrieve a document by its ID.

    Use this when you have a specific document ID (from memory_store, memory_query, etc.)
    and want to retrieve the full content.

    Also accepts:
    - Message IDs (msg_*) — returns the message in the same shape as
      memory_get_messages(message_id=...), same permission rules.
    - Unique ID prefixes of 12+ chars, with or without the type prefix
      (e.g. "7cc0b78f0e53" or "learning_7cc0b78f0e53" for
      "learning_7cc0b78f0e53b4bb"). Ambiguous prefixes return the candidates.

    Args:
        session_id: Your session ID
        doc_id: The document ID (e.g., "34e6c10ceecf9b59" or full ID)
        project: Project to search (omit to search all projects + shared)
    """
    error = require_session(session_id)
    if error:
        return error

    # ── Message dispatch (backlog_f6f950b3b4ce) ──
    # Messages live in Mongo, not Chroma. Same auth + read-marking semantics
    # as memory_get_messages(message_id=...); entry shape shared via
    # _message_entry so the two surfaces cannot diverge.
    if doc_id.startswith("msg_"):
        from shared_memory.tools.messaging import _mark_messages_read, _message_entry
        from shared_memory.tools.projects import _is_project_admin

        db = get_mongo()
        if db is None:
            return json.dumps({"found": False, "id": doc_id, "error": "MongoDB unavailable"})
        doc = db.messages.find_one({"_id": doc_id})
        if not doc:
            return json.dumps({
                "found": False,
                "id": doc_id,
                "error": f"Message not found: {doc_id}"
            }, indent=2)
        session_info = active_sessions[session_id]
        my_instance = session_info["claude_instance"]
        my_project = normalize_project(session_info.get("project", ""))
        my_role = session_info.get("role", "agent")
        is_admin = (my_role in ("admin", "user")) or _is_project_admin(db, my_project, my_instance)
        if not is_admin:
            from shared_memory.tools.messaging import message_access_error
            denied = message_access_error(doc, my_instance, my_project)
            if denied:
                return json.dumps({"found": False, "id": doc_id, "error": denied}, indent=2)
        # Body-pull marks read — canonical read of your own message; skip when
        # an admin peeks at someone else's (don't mark read on their behalf).
        if doc.get("to_instance", doc.get("to")) in (my_instance, "*"):
            _mark_messages_read(db, [doc["_id"]], my_instance)
        return json.dumps({
            "found": True,
            "id": doc_id,
            "collection": "messages",
            "type": "message",
            "message": _message_entry(doc)
        }, indent=2)

    chroma = await get_chroma()

    if project:
        project = normalize_project(project)

    # Build list of collections to search
    collections_to_search = []

    if project:
        # Search specific project + shared collections
        collections_to_search.append(await get_project_collection(chroma, project))
        collections_to_search.append(await get_shared_collection(chroma, "patterns"))
        collections_to_search.append(await get_shared_collection(chroma, "context"))
        collections_to_search.append(await get_shared_collection(chroma, "work"))
    else:
        # Search all collections (a scoped key: its own projects + shared,
        # so another project's doc reads as not found — tenant isolation R4)
        _sess_info = active_sessions.get(session_id)
        all_collections = await chroma.list_collections()
        for col in all_collections:
            if ((col.name.startswith(PROJECT_PREFIX) or col.name.startswith(SHARED_PREFIX))
                    and collection_allowed(_sess_info, col.name)):
                collections_to_search.append(col)

    async def _found_response(col, found_id: str, meta: dict, doc: str,
                              resolved_from: str = None) -> str:
        # Update access tracking
        meta["access_count"] = meta.get("access_count", 0) + 1
        meta["last_accessed"] = utc_now_iso()
        await col.update(ids=[found_id], metadatas=[meta])

        payload = {
            "found": True,
            "id": found_id,
            "collection": col.name,
            "title": meta.get("title", "Untitled"),
            "type": meta.get("type", "unknown"),
            "status": meta.get("status", "active"),
            # Collection wins when the metadata copy is absent — see
            # project_from_collection(). Learnings have never carried the key.
            "project": meta.get("project") or project_from_collection(col.name),
            "tags": json.loads(meta.get("tags", "[]")),
            "created": meta.get("created"),
            "updated": meta.get("updated"),
            # Creation identity (interface:recall-v0 §authored_by; the
            # get_by_id surface gap was a proven false-clear trap,
            # backlog_601d268dbe6b). Null = pre-identity-capture doc —
            # consumers fail open.
            "authored_by": meta.get("claude_instance"),
            "verification": meta.get("verification") or "unreviewed",
            "content": doc
        }
        if meta.get("verified_by"):
            payload["verified_by"] = meta.get("verified_by")
            payload["verified_at"] = meta.get("verified_at")
            if meta.get("verification_reason"):
                payload["verification_reason"] = meta.get("verification_reason")
        if resolved_from:
            payload["resolved_from_prefix"] = resolved_from
        # Backlog tickets: their fields + comment thread (interface:backlog-ideas-comments-v0 §2).
        if meta.get("type") == "backlog":
            for _k in ("backlog_status", "priority", "assigned_to", "target_version", "created_by"):
                if meta.get(_k):
                    payload[_k] = meta[_k]
            try:
                from shared_memory.backlog_comments import list_comments
                _db = get_mongo()
                _cm = list_comments(_db, found_id) if _db is not None else []
                if _cm:
                    payload["comments"] = _cm
            except Exception as e:  # noqa: BLE001
                log.warning("get_by_id: backlog comments failed for %s: %s", found_id, e)
        # Facets ride the follow-through surface too (get_by_id is the
        # documented pointer-chase for /recall). Best-effort, learnings only.
        if found_id.startswith("learning_"):
            try:
                from shared_memory.facets import (
                    SHAPE_LABELS,
                    get_facets_for_ids,
                    modality_shape,
                )
                f = get_facets_for_ids(get_mongo(), [found_id]).get(found_id)
                if f:
                    payload["facets"] = f
                _shape = modality_shape(meta.get("title", ""), doc)
                if _shape:
                    payload["shape"] = _shape
                    payload["shape_note"] = (
                        f"{SHAPE_LABELS[_shape]}: this doc's body declares a proposal "
                        f"or an undeployed state — read the body, not the claim."
                    )
            except Exception:
                pass
        # Pull-through join (recall_metrics): if this doc was recall-injected
        # to this project in the last 24h, this fetch IS the follow-through
        # the A2(ii) metric wants. Best-effort, one indexed read.
        try:
            from shared_memory.recall_metrics import log_pull_if_injected
            _sess = active_sessions.get(session_id, {})
            log_pull_if_injected(get_mongo(), found_id,
                                 _sess.get("claude_instance"),
                                 _sess.get("project"))
        except Exception:
            pass
        return json.dumps(payload, indent=2)

    # Exact-ID lookup
    for col in collections_to_search:
        try:
            result = await col.get(
                ids=[doc_id],
                include=["metadatas", "documents"]
            )

            if result["ids"]:
                meta = result["metadatas"][0]
                doc = result["documents"][0] if result["documents"] else ""
                return await _found_response(col, doc_id, meta, doc)
        except Exception:
            continue

    # ── Prefix resolution fallback (backlog_fa06355f851b) ──
    # Agents cite 12-char ID prefixes in messages/logs. On exact miss, scan
    # ids (cheap, ids-only get) for a unique startswith match. A typed input
    # ("learning_abc...") only matches that type; a bare hex input matches
    # against each id's post-type tail. Minimum 12 chars of tail to keep
    # matches meaningful.
    tail = doc_id.split("_", 1)[1] if "_" in doc_id else doc_id
    if len(tail) >= 12:
        matches = {}  # full_id -> collection (dedupe: same id in 2 collections)
        for col in collections_to_search:
            try:
                res = await col.get(include=[])
                for fid in res["ids"]:
                    if fid in matches:
                        continue
                    if "_" in doc_id:
                        matched = fid.startswith(doc_id)
                    else:
                        ftail = fid.split("_", 1)[1] if "_" in fid else fid
                        matched = fid.startswith(doc_id) or ftail.startswith(doc_id)
                    if matched:
                        matches[fid] = col
            except Exception:
                continue

        if len(matches) == 1:
            fid, col = next(iter(matches.items()))
            try:
                result = await col.get(ids=[fid], include=["metadatas", "documents"])
                if result["ids"]:
                    meta = result["metadatas"][0]
                    doc = result["documents"][0] if result["documents"] else ""
                    return await _found_response(col, fid, meta, doc,
                                                 resolved_from=doc_id)
            except Exception:
                pass
        elif len(matches) > 1:
            return json.dumps({
                "found": False,
                "id": doc_id,
                "error": f"Ambiguous prefix: {len(matches)} documents match",
                "candidates": sorted(matches.keys())[:10]
            }, indent=2)

    return json.dumps({
        "found": False,
        "id": doc_id,
        "error": f"Document not found with ID: {doc_id}",
        "hint": "Try memory_query() to search by content, or check the project parameter. "
                "ID prefixes need at least 12 chars (excluding the type prefix); "
                "msg_* IDs resolve from the message store."
    }, indent=2)


@mcp.tool()
async def memory_get_active_work(
    session_id: str,
    project: str = None,
    instance: str = None,
    since_hours: int = None,
    limit: int = 20,
    ctx: Context = None
) -> str:
    """
    See what other Claudes are currently working on.

    Use this to:
    - Avoid working on the same files
    - Understand what's in progress
    - Coordinate with other Claude instances

    Args:
        session_id: Your session ID
        project: Filter by project (omit for all projects)
        instance: Filter by specific Claude instance name
        since_hours: Only show work updated within this many hours
        limit: Maximum results to return (default 20)
    """
    error = require_session(session_id)
    if error:
        return error

    chroma = await get_chroma()

    if project:
        project = normalize_project(project)

    # A scoped key sees only its own projects' agents and work (tenant
    # isolation R5); _me is None-scoped for everyone else.
    _me = active_sessions.get(session_id)

    # Get from active sessions (in-memory)
    active_work = []
    since_cutoff = None
    if since_hours:
        since_cutoff = (utc_now() - timedelta(hours=since_hours)).isoformat()

    for sid, info in active_sessions.items():
        if sid != session_id:
            # Service principals are invisible to active-work enumeration
            # (design:identity-lifecycle-v0 Mechanism A) — this is the one
            # enumerator keyed off the session rather than a registry row.
            if info.get("is_principal"):
                continue
            if project and normalize_project(info["project"]) != project:
                continue
            if not project_allowed(_me, info.get("project")):
                continue
            if instance and info["claude_instance"] != instance:
                continue
            if since_cutoff and info.get("last_activity", "") < since_cutoff:
                continue
            active_work.append({
                "session_id": sid,
                "claude_instance": info["claude_instance"],
                "project": info["project"],
                "task": info["task"],
                "started": info["started"],
                "last_activity": info["last_activity"]
            })

    # Apply limit to active sessions
    active_work = active_work[:limit]

    # Also get recent work items from Chroma
    work_collection = await get_shared_collection(chroma, "work")
    cutoff = (utc_now() - timedelta(hours=OVERLAP_WINDOW_HOURS)).isoformat()

    where_filter = None
    if project:
        where_filter = {"project": project}

    try:
        recent = await work_collection.get(
            where=where_filter,
            include=["documents", "metadatas"]
        )

        recent_work = []
        if recent["documents"]:
            for doc, meta in zip(recent["documents"], recent["metadatas"]):
                updated = meta.get("updated", "")
                if updated < cutoff:
                    continue
                if not project_allowed(_me, meta.get("project")):
                    continue
                recent_work.append({
                    "title": meta.get("title"),
                    "status": meta.get("status"),
                    "claude": meta.get("claude_instance"),
                    "project": meta.get("project"),
                    "files": json.loads(meta.get("files_touched", "[]")),
                    "updated": meta.get("updated")
                })
    except Exception:
        recent_work = []

    # Plugin sessions carry the client's boilerplate task ("junto-inbox
    # channel plugin") on every agent (backlog_df486507318c). Show the
    # identity's real task instead: its other session's, else its newest
    # work-item title in the window, else "".
    from shared_memory.tools.sessions import _display_task
    real_task = {}
    for info in active_sessions.values():
        t = _display_task(info.get("task"))
        if t:
            real_task.setdefault((info["claude_instance"], info["project"]), t)
    for w in sorted(recent_work, key=lambda w: w.get("updated") or "", reverse=True):
        if w.get("title"):
            real_task.setdefault((w.get("claude"), w.get("project")), w["title"])
    for row in active_work:
        if not _display_task(row["task"]):
            row["task"] = real_task.get((row["claude_instance"], row["project"]), "")

    # NEW: Include blocked agents info
    blocked_agents = []
    for sid, info in active_sessions.items():
        if info.get("blocked_by") and project_allowed(_me, info.get("project")):
            blocked_agents.append({
                "agent": info.get("claude_instance"),
                "waiting_for": info.get("blocked_by"),
                "signal": info.get("waiting_for_signal"),
                "reason": info.get("blocked_reason")
            })

    # NEW: Include recent signals
    cleanup_stale_signals()
    recent_signals = list(active_signals.values())
    if scoped_projects(_me) is not None:
        # A signal carries no project; resolve it from the sender's session
        # and drop it when that session is gone or out of scope.
        recent_signals = [
            sig for sig in recent_signals
            if (active_sessions.get(sig.get("from_session")) or {}).get("project")
            and project_allowed(_me, active_sessions[sig["from_session"]]["project"])
        ]
    recent_signals = recent_signals[:10]

    return json.dumps({
        "currently_active": active_work[:limit],
        "blocked_agents": blocked_agents[:limit],
        "recent_signals": recent_signals[:10],
        "recent_work_items": recent_work[:limit],
        "overlap_window_hours": OVERLAP_WINDOW_HOURS
    }, indent=2)
