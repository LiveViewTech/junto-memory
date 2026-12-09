"""Session management tools - start and end Claude sessions."""

import json
import uuid
from datetime import timedelta
from typing import Any, Dict, List, Union

from mcp.server.fastmcp import Context

from shared_memory.app import mcp
from shared_memory.clients import get_chroma, get_mongo
from shared_memory.helpers import (
    _match_path_patterns,
    cleanup_stale_sessions,
    generate_doc_id,
    get_blocking_others,
    get_interface_updates,
    get_pending_signals,
    get_project_collection,
    get_recent_modifications,
    get_relevant_locks_for_session,
    get_shared_collection,
    normalize_project,
    release_session_locks,
    require_session,
    utc_now,
    utc_now_iso,
)
from shared_memory.state import active_sessions

# Curated "use-when" hints for tools agents commonly miss in deferred-tool-load
# harnesses (Claude Code et al.), where only tool *names* appear until a
# ToolSearch. Surfaced in every memory_start_session response so the discovery
# work doesn't depend on name-scanning alone.
#
# Design constraints (see backlog notable_tools follow-up):
#  - Capped at 5 entries. Bounds the token cost of every session start.
#  - NO rotation. This block is byte-stable across calls on purpose — the
#    response is assembled stable→dynamic for Anthropic prefix-cache hits
#    (see the field-order note below). Rotating would change the prefix every
#    call and forfeit that. If the list outgrows 5, prune — don't rotate.
#  - Edit this constant when the tool surface changes; keep the most
#    impactful/recently-added tools at the top.
NOTABLE_TOOLS = [
    {"tool": "memory_set_reminder",
     "when": "Schedule a message to your future self (or a peer) at a specific time — deadlines, follow-ups, 'ping me after X'."},
    {"tool": "memory_find_function",
     "when": "BEFORE writing any function — 200+ are already registered; check if it exists first."},
    {"tool": "memory_register_function",
     "when": "AFTER writing/modifying a function — register name, file:line, purpose, gotchas so the next agent doesn't re-read your file."},
    {"tool": "memory_define_spec",
     "when": "Publish an interface contract (API shape, schema, topic) with spec_type='interface' BEFORE coding both sides of a boundary."},
    {"tool": "memory_record_learning",
     "when": "Hit a non-obvious bug, gotcha, or >10-min debug? Record it immediately — don't wait for park."},
]


def _active_component_peers(db, project, instance, subscribed_components,
                            window_minutes=15, limit=20):
    """Other agents recently active in any of `instance`'s subscribed components.

    design:unified-messaging-v0 Stage 1 (ADDRESSING). Reads the PERSISTENT
    agent_directory (not just in-process active_sessions) so it also catches
    peers connected to a federated peer server. Best-effort: returns [] on a
    missing db or any error — must never fail session start.

    15-min activity window: one heartbeat-ish span, deliberately wider than the
    5-min message-recency window — a teammate who parked 10 min ago is still
    "who's in your component". Self and duplicate instances are filtered; each
    peer reports only the components it shares with the caller.
    """
    subs = [c for c in (subscribed_components or []) if c]
    if not subs or db is None:
        return []
    peers = []
    try:
        cutoff = utc_now() - timedelta(minutes=window_minutes)
        seen = set()
        for peer in db.agent_directory.find(
            {
                "project": project,
                "subscribed_components": {"$in": subs},
                "last_seen": {"$gt": cutoff},
            },
            {"instance": 1, "subscribed_components": 1, "last_task": 1},
        ):
            name = peer.get("instance")
            if not name or name == instance or name in seen:
                continue
            seen.add(name)
            shared = [
                c for c in (peer.get("subscribed_components") or []) if c in subs
            ]
            peers.append({
                "agent": name,
                "components": shared,
                "task": (peer.get("last_task") or "")[:50],
            })
            if len(peers) >= limit:
                break
    except Exception as e:
        print(f"[MCP] Component-peer lookup failed (non-fatal): {e}")
    return peers


# Task strings a CLIENT passes on every session (not a description of this
# session's work). In a park-summary title the facet model reads them as the
# doc's subject: 52 claims credited "the junto-inbox channel plugin" with
# other agents' work (librarian nightly 2026-10-15).
_BOILERPLATE_TASKS = {"junto-inbox channel plugin"}


def park_title_task_hint(task) -> str:
    """Task suffix for a park-summary title; empty for client boilerplate."""
    hint = (task or "").strip()
    if hint.lower() in _BOILERPLATE_TASKS:
        return ""
    return hint[:60]


def session_title(task, summary, limit: int) -> str:
    """Handoff/work-item title: the session's task, or the summary's first line
    when the task is empty or client boilerplate (librarian 10-23/24: 1,664
    docs titled "Handoff: junto-inbox channel plugin")."""
    hint = park_title_task_hint(task)
    if not hint:
        hint = next((ln.strip(" #*-") for ln in (summary or "").splitlines()
                     if ln.strip(" #*-")), "")
    return hint[:limit]


_RUNTIME_MAX_KEYS = 20

# Served only to sessions that receive a role guideline layer
# (design:agent-roles-v0 §4, Tom 2026-12-02).
ROLE_PRECEDENCE_RULE = (
    "GUIDELINE LAYERS: rules tagged [project:...] beat rules tagged [role:...], "
    "which beat untagged global rules. If two layers genuinely conflict, follow "
    "the higher layer AND tell the user once which rules conflict, so it gets "
    "verified and fixed. Never resolve a real conflict silently."
)


# Prefix on every rule from the global-invariant layer (design:agent-roles-v0
# §4, layer 1). Self-describing, so it is served to every session without an
# extra precedence rule; sessions with no invariant rows are unchanged.
INVARIANT_LABEL = "[INVARIANT: no project or role rule overrides this]"


def _clean_runtime(runtime) -> Union[Dict[str, Any], None]:
    """Self-reported runtime (design:agent-roles-v0 §7) → a small JSON-safe dict.

    Keeps scalar values and one level of scalar-valued dicts (capabilities);
    drops anything else. None for a missing, empty or non-dict input.
    """
    if not isinstance(runtime, dict):
        return None
    scalar = (str, int, float, bool)
    out: Dict[str, Any] = {}
    def _key_ok(k) -> bool:  # Mongo-safe (persisted_sessions, agent_directory)
        return isinstance(k, str) and k and "." not in k and not k.startswith("$")

    for k, v in list(runtime.items())[:_RUNTIME_MAX_KEYS]:
        if not _key_ok(k):
            continue
        if isinstance(v, str):
            out[k] = v[:200]
        elif isinstance(v, scalar):
            out[k] = v
        elif isinstance(v, dict):
            sub = {sk: (sv[:200] if isinstance(sv, str) else sv)
                   for sk, sv in list(v.items())[:_RUNTIME_MAX_KEYS]
                   if _key_ok(sk) and isinstance(sv, scalar)}
            if sub:
                out[k] = sub
    return out or None


def guidelines_hash(rules) -> str:
    """Short content hash of a served guideline block (the corpus `version`
    counter is not bumped on rule edits, so it can't key a cache)."""
    import hashlib
    return hashlib.sha256("\n".join(rules).encode("utf-8")).hexdigest()[:16]


def _display_task(task) -> str:
    hint = (task or "").strip()
    return "" if hint.lower() in _BOILERPLATE_TASKS else hint


@mcp.tool()
async def memory_start_session(
    project: str,
    claude_instance: str = "unknown",
    task_description: str = "",
    tmux_target: str = None,
    role_description: str = None,
    working_directory: str = None,
    spawned_by: str = None,
    api_key: str = None,
    subscribed_components: List[str] = None,
    aliases: List[str] = None,
    principal: bool = False,
    guidelines_held: str = None,
    timezone: str = None,
    roles: List[str] = None,
    tech: List[str] = None,
    runtime: Dict = None,
    resume: bool = False,
    task_signals: bool = False,
    rebind_session_id: str = None,
    ctx: Context = None
) -> str:
    """
    START HERE - Call this first before any other memory tools.

    Registers your session and returns:
    - Your session ID (required for all other calls)
    - Recent relevant learnings for your project
    - Active work by other Claudes (avoid conflicts)
    - Handoff notes from previous sessions
    - Active file locks in your working area
    - Signals from other agents (completion notifications)
    - Who you might be blocking
    - Interface updates since your last session

    You MUST call this at the start of your work.

    Args:
        project: Project you're working on (e.g., 'emailtriage', 'nimbus')
        claude_instance: Identifier for this agent (e.g., 'main', 'agent-1')
        task_description: Brief description of what you're about to work on
        tmux_target: Optional delivery target routing string (opaque, used by
            external dispatcher; leave blank unless your setup uses one)
        role_description: What this agent does (e.g., 'Core triage/classification engine').
            Set once - persists across sessions. Other agents can discover you via memory_list_agents.
        working_directory: Your working directory path. Used to auto-identify your agent name
            if path patterns are registered for this project.
        spawned_by: Parent agent that spawned this worker (for worker tier agents).
        api_key: API key for authentication (required when MCP_AUTH_ENABLED=true).
        subscribed_components: Optional list of component names (sub-groups under
            this project) this agent is working in (design:unified-messaging-v0
            Stage 1 — ADDRESSING). Persisted on the agent_directory record;
            session start surfaces a `component_peers` list of OTHER agents
            recently active in any of these components. Stage 1 is discovery
            only — component-addressed pub/sub delivery + claiming arrive in
            Stages 2-3. Omit (default) for nimbus's direct-send world.
        aliases: Optional alternate names this agent should also receive
            messages under (e.g. a lead agent claiming "coordinator"). Senders
            addressing any alias are redirected to this agent. Enforced unique
            per project — an alias that collides with a live agent name or
            another agent's alias is rejected (surfaced in `registry_warning`).
            None = leave existing aliases untouched; [] = clear them.
        timezone: Optional IANA time zone for this agent (e.g. "America/Denver").
            Persisted on the agent_directory record; the idle-park nudge uses it
            for the agent's local time and DAY/NIGHT verdict. None = leave the
            stored value untouched. An invalid name is ignored and reported in
            `timezone_warning`.
        principal: Service-principal session mode (design:identity-lifecycle-v0
            Mechanism A; first consumer: subConscience runtime subs). Requires a
            VALIDATED api key (arg or Bearer header) — keyless/soft-auth
            sessions are rejected as principals. The session authenticates and
            scopes like any other, but is INVISIBLE BY CONSTRUCTION: no
            registered_agents row, no agent_directory row, and it is filtered
            from active-work / other-claudes enumeration. A principal can never
            be a message RECIPIENT (send-validation is roster-based, and there
            is no roster row). Lifecycle = key lifecycle (revoke to kill).
        guidelines_held: The `guidelines.hash` from an earlier start_session
            response that is STILL IN YOUR CONTEXT (reconnect after "Session
            not found"). If it matches, `guidelines` comes back as a short
            unchanged stub instead of the full rules. Never pass it after
            /clear. (interface:start-session-guidelines-held-v0)
        roles: The KIND of work you do, e.g. ["coder"] or ["qa"]
            (design:agent-roles-v0). Roles are a FIXED list (memory_admin
            role_list; aliases like "tester" resolve). An unknown role is
            dropped with a role_warnings line; the session still starts.
            Selects role guidelines, role skills and role learnings. Omit to
            use your registered profile's roles (or none). One role per agent
            is standard practice.
        tech: Technologies you work in, e.g. ["csharp", "typescript"]. Omit to
            inherit the project's registered stack (technical roles only).
        runtime: What you run on, e.g. {"harness": "claude-code", "model":
            "claude-opus-5-5", "context_window": 1000000, "backend": "plan"}.
            Stored on the session; stamps your learnings' authoring_model.
        resume: True = the MINIMAL reply for a fresh session that already
            holds its identity layer (guidelines, skills, tools) in context:
            session_id, guidelines (pass guidelines_held for the short stub),
            directives, roles/tech, one-shot warnings, and `unread` counts
            (same lane semantics as get_messages, plus a signals count). The
            learnings/patterns/active-work/locks/modifications blocks are
            omitted and not computed; side effects are unchanged. The reply
            carries `resume: true`. (interface:start-session-resume-v0)
        task_signals: True = THIS session's inbox subscriptions also receive
            `notifications/junto/task` pushes (started/completed/abandoned/
            answered) for this agent. Hosts like Apron set it; agents don't
            need to. Re-pass it after every reconnect: the push is bound to
            the transport that called start_session. Missed events:
            memory_task_events. (interface:junto-task-boundary-v0)
        rebind_session_id: Reconnect without a new session (resume-v0 1.2.0).
            Pass the session_id this agent held before its transport dropped.
            If that session is still active (or restored after a restart) and
            has the SAME project + claude_instance, THIS transport is bound to
            it and its id comes back; no new session is created. Auth (role,
            projects, principal) is worked out from THIS call, never inherited,
            and this call's fields (task, roles/tech, runtime, task_signals...)
            replace the session's. Otherwise (unknown, ended, idle-expired,
            another agent, or a principal) a new session starts as usual. The
            reply carries `rebound: true|false` whenever this is passed.
    """
    # Cleanup stale sessions on each new session start
    cleanup_stale_sessions()

    # Assistant escheat sweep BEFORE the reaper (design:assistant-escheat-v0
    # §5 ordering): idle assistants' specs transfer and open mail re-homes,
    # which clears the obligations the reap guard would otherwise block on.
    # Throttled internally; best-effort — never blocks a session start.
    try:
        from shared_memory.clients import get_chroma as _esch_chroma
        from shared_memory.identity_gc import maybe_escheat_assistants
        await maybe_escheat_assistants(get_mongo(), await _esch_chroma(), active_sessions)
    except Exception as _esch_err:  # noqa: BLE001
        print(f"[MCP] assistant escheat sweep failed (non-fatal): {_esch_err}")

    # Pending-agent GC scan (design:identity-lifecycle-v0 Mechanism B).
    # Throttled + pending-tier-scoped inside; default-disabled by env knob.
    # Best-effort: a GC failure must never block a session start.
    try:
        from shared_memory.identity_gc import maybe_reap_pending_agents
        maybe_reap_pending_agents(get_mongo(), active_sessions)
    except Exception as _gc_err:  # noqa: BLE001
        print(f"[MCP] pending-agent GC scan failed (non-fatal): {_gc_err}")

    # ── Drain gate ──
    # When an operator has set drain=true via memory_admin (typically during a
    # graceful-restart prep window), refuse NEW sessions. Existing sessions
    # continue to work. The flag is in-memory and clears on the next process
    # restart by design.
    from shared_memory.restart import drain_error_payload, is_draining
    draining, _ = is_draining()
    if draining:
        return json.dumps(drain_error_payload())

    # ── Authentication (Path B soft-auth) ──
    # Posture: when AUTH_ENABLED=true and no api_key is presented, fall through
    # as default role="agent" instead of rejecting. This lets existing agents
    # connect without keys while still requiring a real key for elevated tiers
    # (user/admin/owner). Invalid keys remain hard-rejected.
    _auth_role = "agent"  # default when auth disabled OR soft-auth fallback
    _auth_projects = []   # empty = all projects
    _key_validated = False  # true only when a real key passed validate_api_key
    try:
        from shared_memory.auth import AUTH_ENABLED, check_project_access, get_header_api_key, validate_api_key
        if AUTH_ENABLED:
            # Header-auth fallback (design:header-auth-v0): when no per-tool
            # api_key arg is supplied, fall back to the Authorization: Bearer
            # key parsed by the ASGI middleware into a contextvar. The explicit
            # arg always wins; keyless (no arg, no header) still soft-falls to
            # role=agent below.
            if not api_key:
                api_key = get_header_api_key()
            if api_key:
                key_info = validate_api_key(api_key)
                if not key_info:
                    try:
                        from shared_memory.audit import log_audit
                        log_audit("auth.failed", claude_instance, project,
                                  {"reason": "invalid_key"})
                    except Exception:
                        pass
                    return json.dumps({"error": "Invalid or revoked API key."})

                _auth_role = key_info["role"]
                _auth_projects = key_info.get("projects", [])
                _key_validated = True

                # Tenant isolation: check project access
                if not check_project_access(_auth_projects, project):
                    try:
                        from shared_memory.audit import log_audit
                        log_audit("auth.project_denied", claude_instance, project,
                                  {"key_name": key_info["name"], "allowed": _auth_projects})
                    except Exception:
                        pass
                    return json.dumps({
                        "error": f"Access denied: your API key does not have access to project '{project}'.",
                        "allowed_projects": _auth_projects,
                    })
            else:
                # No key presented. Two rejection gates (design:auth-origin-trust-v0):
                #   1. REQUIRE_KEY — reject EVERY keyless session, any origin. The
                #      correct posture when the transport sets no tunnel header (so
                #      origin-trust can't tell trusted-LAN from remote) and all
                #      clients already hold keys (e.g. a Tailscale-only server).
                #   2. TUNNEL_REQUIRES_KEY — reject keyless traffic detected as
                #      tunnel-origin (CF-Connecting-IP present).
                # Otherwise keyless → agent tier (LAN/local soft-fallback).
                from shared_memory.auth import REQUIRE_KEY, TUNNEL_REQUIRES_KEY, get_via_tunnel
                if REQUIRE_KEY or (TUNNEL_REQUIRES_KEY and get_via_tunnel()):
                    _reject_reason = "no_api_key_required" if REQUIRE_KEY else "no_api_key_via_tunnel"
                    try:
                        from shared_memory.audit import log_audit
                        log_audit("auth.keyless_rejected", claude_instance, project,
                                  {"reason": _reject_reason})
                    except Exception:
                        pass
                    return json.dumps({
                        "error": (
                            "This server requires an API key. Provide an "
                            "'Authorization: Bearer <key>' header (or pass api_key). "
                            "Contact the operator for a key."
                        ),
                        "auth_required": True,
                    })
                # LAN/local keyless → agent tier (logged so we see who's still missing keys).
                print(f"[MCP] soft-auth: unauthenticated LAN/local session {claude_instance}@{project} → agent tier")
                try:
                    from shared_memory.audit import log_audit
                    log_audit("auth.soft_fallback", claude_instance, project,
                              {"reason": "no_api_key", "via_tunnel": False})
                except Exception:
                    pass
    except ImportError:
        pass  # auth module not available, continue without auth

    # ── Service-principal gate (design:identity-lifecycle-v0 Mechanism A) ──
    # A principal session MUST ride a validated key: identity comes from key
    # issuance, and revoking the key is the ONLY lifecycle exit. Letting a
    # keyless/soft-auth caller go invisible would mean unattributable,
    # unrevokable sessions.
    if principal and not _key_validated:
        try:
            from shared_memory.audit import log_audit
            log_audit("auth.principal_rejected", claude_instance, project,
                      {"reason": "no_validated_key"})
        except Exception:
            pass
        return json.dumps({
            "error": (
                "principal=True requires a validated API key (api_key arg or "
                "Authorization: Bearer header). Keyless/soft-auth sessions "
                "cannot be service principals."
            ),
        })

    # Normalize project name (single source of truth: helpers.normalize_project)
    normalized_project = normalize_project(project)
    project = normalized_project

    # ── Rename-alias redirect ──
    # If the (project, agent) being requested has an active rename alias,
    # transparently redirect to the new identity and surface a warning so
    # operators see they're using a stale name. Aliases auto-expire after 30d.
    _rename_redirect_warning = None
    try:
        db_for_alias = get_mongo()
        if db_for_alias is not None:
            from shared_memory.tools.rename import resolve_agent_alias
            redirect = resolve_agent_alias(db_for_alias, normalized_project, claude_instance)
            if redirect:
                new_proj, new_agent, alias_doc = redirect
                _rename_redirect_warning = (
                    f"Rename alias active: '{claude_instance}@{normalized_project}' "
                    f"redirected to '{new_agent}@{new_proj}'. "
                    f"Update CLAUDE.md before alias expiry "
                    f"({alias_doc.get('expires_at')})."
                )
                normalized_project = new_proj
                project = new_proj
                claude_instance = new_agent
                try:
                    from shared_memory.audit import log_audit
                    log_audit("rename.alias_redirect", claude_instance, project, {
                        "alias_id": alias_doc.get("_id") if isinstance(alias_doc, dict) else None,
                        "from_project": alias_doc.get("from_project") if isinstance(alias_doc, dict) else None,
                        "from_agent": alias_doc.get("from_agent") if isinstance(alias_doc, dict) else None,
                    })
                except Exception:
                    pass
    except Exception:
        pass  # Best-effort; never block session start on alias check

    # ── Registry awareness ──
    _needs_role_description = False
    _timezone_warning = None
    _registry_warning = None
    _identity_suggestion = None
    _is_worker = False
    # design:agent-roles-v0 inputs, filled from the registry rows below.
    _agent_profile = None
    _project_stack = None

    try:
        db = get_mongo()
        # Principals skip the ENTIRE registry block: no registered_agents
        # auto-register, no agent_directory upsert, no aliases — invisible by
        # construction (no row exists to filter out of any roster surface).
        if db is not None and not principal:
            registered_project = db.projects.find_one({"name": normalized_project})
            _project_stack = (registered_project or {}).get("stack")

            # Path-to-identity: if instance is unknown and working_directory provided,
            # try to match against registered path patterns
            if claude_instance == "unknown" and working_directory and registered_project:
                agents = list(db.registered_agents.find(
                    {"project": normalized_project, "path_patterns": {"$ne": []}},
                    {"name": 1, "path_patterns": 1}
                ))
                for agent in agents:
                    if _match_path_patterns(working_directory, agent.get("path_patterns", [])):
                        _identity_suggestion = agent["name"]
                        break

            # Check if agent is registered (for named agents)
            if registered_project and claude_instance != "unknown":
                registered_agent = db.registered_agents.find_one({
                    "project": normalized_project,
                    "name": claude_instance
                })
                if registered_agent and registered_agent.get("tier") == "retired":
                    # Terminal identity (identity-lifecycle Mechanism C):
                    # retired agents cannot start sessions. Deliberate
                    # un-retire path: memory_project update_agent tier='named'.
                    return json.dumps({"error": (
                        f"Identity '{claude_instance}@{normalized_project}' is "
                        f"RETIRED (decommissioned "
                        f"{registered_agent.get('retired_at')}, by "
                        f"{registered_agent.get('retired_by', 'unknown')}). "
                        "Retired identities cannot start sessions. If this "
                        "agent has a legitimate new purpose, an admin can "
                        "un-retire it via memory_project(action='update_agent', "
                        "tier='named'), or use a new name."
                    ), "retired": True})
                if registered_agent:
                    _agent_profile = registered_agent.get("profile")
                    # Update last_seen on the registered agent
                    db.registered_agents.update_one(
                        {"project": normalized_project, "name": claude_instance},
                        {"$set": {"last_seen": utc_now()}, "$inc": {"session_count": 1}}
                    )
                else:
                    # Agent not registered in project registry
                    if claude_instance.startswith("worker_") or spawned_by:
                        # Worker self-registration - limited capabilities
                        _is_worker = True
                    else:
                        # Auto-register as "pending" tier — full tool access,
                        # coordinator gets notified to approve
                        _reg_fields = {
                            "project": normalized_project,
                            "name": claude_instance,
                            "tier": "pending",
                            "last_seen": utc_now(),
                            "auto_registered": True,
                        }
                        # Assistant-class classification at the front door
                        # (design:assistant-escheat-v0 §2, RATIFIED 2026-08-07):
                        # human-companion chats register by naming convention;
                        # the class marks them for the escheat sweeps instead
                        # of accumulating as permanently-unreapable ghosts.
                        try:
                            from shared_memory.identity_gc import classify_assistant
                            _escheat_to = classify_assistant(
                                db, normalized_project, claude_instance
                            )
                            if _escheat_to is not None:
                                _reg_fields["agent_class"] = "assistant"
                                _reg_fields["escheat_to"] = _escheat_to
                        except Exception:
                            pass
                        db.registered_agents.update_one(
                            {"project": normalized_project, "name": claude_instance},
                            {"$set": _reg_fields, "$inc": {"session_count": 1}},
                            upsert=True
                        )
                        valid_agents = [a["name"] for a in db.registered_agents.find(
                            {"project": normalized_project}, {"name": 1}
                        )]
                        _registry_warning = (
                            f"Agent '{claude_instance}' auto-registered in project '{normalized_project}' "
                            f"with 'pending' tier (full tool access). A coordinator should confirm with: "
                            f"memory_project(action='update_agent', name='{normalized_project}', "
                            f"agent='{claude_instance}', tier='named'). "
                            f"Other agents: {', '.join(a for a in valid_agents if a != claude_instance) or 'none'}"
                        )
                        # Notify coordinator if one exists
                        try:
                            coordinator = db.registered_agents.find_one({
                                "project": normalized_project, "tier": "admin"
                            })
                            if coordinator:
                                db.messages.insert_one({
                                    "_id": f"msg_{uuid.uuid4().hex[:12]}",
                                    "from": "system",
                                    "from_project": normalized_project,
                                    "to_instance": coordinator["name"],
                                    "to_project": normalized_project,
                                    "message": (
                                        f"New agent '{claude_instance}' auto-registered on "
                                        f"project '{normalized_project}' with pending tier. "
                                        f"Approve with: memory_project(action='update_agent', "
                                        f"name='{normalized_project}', agent='{claude_instance}', tier='named')"
                                    ),
                                    "priority": "normal",
                                    "category": "info",
                                    "status": "pending",
                                    "created_at": utc_now(),
                                })
                        except Exception:
                            pass  # Non-fatal if notification fails

            # Worker self-registration
            if _is_worker or spawned_by:
                _is_worker = True
                if not claude_instance.startswith("worker_"):
                    claude_instance = f"worker_{uuid.uuid4().hex[:4]}"

            # Auto-register in agent directory (activity tracking, separate from registry)
            update_fields = {
                "last_seen": utc_now(),
                "last_task": task_description or "",
            }
            if tmux_target:
                update_fields["tmux_target"] = tmux_target
            if role_description:
                update_fields["role_description"] = role_description
            if spawned_by:
                update_fields["spawned_by"] = spawned_by
            if timezone is not None:
                from shared_memory.idle_park import valid_timezone
                if valid_timezone(timezone):
                    update_fields["timezone"] = timezone.strip()
                else:
                    _timezone_warning = (f"timezone {timezone!r} is not a valid IANA zone "
                                         "(e.g. 'America/Denver'); not stored")
            # Component subscriptions (design:unified-messaging-v0 Stage 1).
            # Normalize to a clean list of non-empty strings; an explicit empty
            # list clears the subscription (so an agent that moves off a
            # component drops out of its peer list). None = don't touch.
            if subscribed_components is not None:
                seen_comps: set = set()
                clean_comps = []
                for c in subscribed_components:
                    s = (c or "").strip()
                    if s and s not in seen_comps:
                        seen_comps.add(s)
                        clean_comps.append(s)
                update_fields["subscribed_components"] = clean_comps

            insert_defaults = {"first_seen": utc_now()}
            if not role_description:
                insert_defaults["role_description"] = ""

            db.agent_directory.update_one(
                {"project": normalized_project, "instance": claude_instance},
                {
                    "$set": update_fields,
                    "$inc": {"session_count": 1},
                    "$setOnInsert": insert_defaults
                },
                upsert=True
            )

            # Self-declared recipient aliases (e.g. a lead claiming
            # "coordinator"). Persisted on registered_agents — the collection
            # send-validation resolves against. Uniqueness-checked per project.
            if aliases is not None and not _is_worker:
                from shared_memory.tools.projects import persist_agent_aliases
                _alias_result = persist_agent_aliases(
                    db, normalized_project, claude_instance, aliases
                )
                if _alias_result["rejected"]:
                    _rej = "; ".join(
                        f"'{k}' ({v})" for k, v in _alias_result["rejected"].items()
                    )
                    _alias_msg = f"Alias(es) rejected (must be unique per project): {_rej}."
                    _registry_warning = (
                        f"{_registry_warning} {_alias_msg}" if _registry_warning
                        else _alias_msg
                    )

            # Check if agent still needs a role_description
            if not role_description and not _is_worker:
                existing = db.agent_directory.find_one(
                    {"project": normalized_project, "instance": claude_instance}
                )
                if existing and not existing.get("role_description"):
                    _needs_role_description = True
    except Exception as e:
        print(f"[MCP] Agent directory/registry check failed (non-fatal): {e}")

    # Roles / tech / runtime (design:agent-roles-v0). Explicit args win, then
    # the registered profile, then (tech only) the project stack.
    from shared_memory import roles as roles_mod
    _roles, _tech, _role_warnings = roles_mod.resolve_scopes(
        roles, tech, _agent_profile, _project_stack,
        roles_mod.load_registry(get_mongo()) if (roles or (_agent_profile or {}).get("roles")) else None)
    _runtime = _clean_runtime(runtime)
    if runtime is not None and _runtime is None:
        _role_warnings.append("runtime must be an object of simple values; not stored")
    if not principal and (_roles or _tech or _runtime or roles is not None or tech is not None):
        try:
            _db = get_mongo()
            if _db is not None:
                _dir_set = {"roles": _roles, "tech": _tech}
                if _runtime:
                    _dir_set["last_runtime"] = _runtime
                _db.agent_directory.update_one(
                    {"project": normalize_project(project), "instance": claude_instance},
                    {"$set": _dir_set})
        except Exception as e:  # noqa: BLE001 - roster display only
            print(f"[MCP] roles directory write failed (non-fatal): {e}")

    chroma = await get_chroma()

    # Rebind (interface:start-session-resume-v0 1.2.0): reuse the caller's
    # previous session for this new transport instead of piling up a new one.
    _rebound = None
    _prev_session = None
    if rebind_session_id:
        _prev_session = active_sessions.get(rebind_session_id)
        _rebound = bool(
            _prev_session
            and not principal
            and not _prev_session.get("is_principal")
            and _prev_session.get("project") == project
            and _prev_session.get("claude_instance") == claude_instance
        )

    if _rebound:
        session_id = rebind_session_id
    else:
        # Generate session ID
        session_id = f"{project}_{claude_instance}_{uuid.uuid4().hex[:8]}"
        # Ephemeral identities (per-run reporters): the new session replaces the old ones.
        from shared_memory.helpers import replace_ephemeral_sessions
        replace_ephemeral_sessions(project, claude_instance)

    # Register session
    active_sessions[session_id] = {
        "project": project,
        "claude_instance": claude_instance,
        "task": task_description,
        "started": (_prev_session.get("started") if _rebound else None) or utc_now_iso(),
        "last_activity": utc_now_iso(),
        "blocked_by": None,
        "blocked_reason": None,
        "waiting_for_signal": None,
        "tmux_target": tmux_target,
        "role": _auth_role,
        "allowed_projects": _auth_projects,
        # Mechanism A: active_sessions is the auth carrier so a principal MUST
        # have an entry, but every session-keyed enumerator (get_active_work,
        # the other_claudes briefing block) filters on this flag.
        "is_principal": principal,
        "task_signals": bool(task_signals),
        "roles": _roles,
        "tech": _tech,
        "runtime": _runtime,
    }

    try:
        from shared_memory import idle_park
        idle_park.note_session_start(project, claude_instance, task_description)
    except Exception:
        pass  # best-effort: idle-park bookkeeping must never fail a session start

    # Phase C2 inbox auth: bind this app-session to the underlying MCP
    # transport so resource handlers can resolve the caller's identity from
    # mcp._mcp_server.request_context.session.
    try:
        from shared_memory.state import mcp_session_to_app
        if ctx is not None and getattr(ctx, "session", None) is not None:
            mcp_session_to_app[ctx.session] = session_id
    except Exception:
        pass  # binding is best-effort; auth handlers fall back to "unknown"

    # design:push-control-v0 §3 — memory_start_session for this agent opens
    # the recency window. This unblocks the read-side push-suppression
    # filter so suppressed messages surface on the channel-poll path while
    # the agent is plausibly being supervised.
    try:
        db_for_recency = get_mongo()
        # Principals skip the recency bump too — it upserts an agent_directory
        # row, which would undo the registry-skip above.
        if db_for_recency is not None and not principal:
            db_for_recency.agent_directory.update_one(
                {"project": project, "instance": claude_instance},
                {"$set": {"last_human_interaction": utc_now_iso(), "last_seen": utc_now_iso()}},
                upsert=True,
            )
    except Exception:
        pass  # recency bump is best-effort; do not fail session start

    # ── Gather context into local variables, assemble dict at the end ──
    # Field order in the returned JSON is intentionally stable→dynamic for
    # prompt-caching friendliness (backlog_c83b0591babd). Anthropic prefix
    # caching keys on byte-identical prompt prefixes, so big stable blocks
    # (guidelines, tip) go first; the unique session_id and changing per-
    # call queries go last. Pure server-side change, no client API change.

    # Recent learnings (DYNAMIC — task-driven query)
    _learnings_titles = None
    if not resume:
        try:
            proj_collection = await get_project_collection(chroma, project)
            recent_learnings = await proj_collection.query(
                query_texts=[task_description or "recent learnings"],
                n_results=3,
                where={"type": {"$in": ["learning", "gotcha", "handoff"]}}
            )
            if recent_learnings["documents"] and recent_learnings["documents"][0]:
                _titles = [meta.get("title") for meta in recent_learnings["metadatas"][0]]
                if _titles:
                    _learnings_titles = _titles
        except Exception:
            pass

    # Shared patterns (DYNAMIC — task-driven query)
    _patterns_titles = None
    if not resume:
        try:
            shared = await get_shared_collection(chroma, "patterns")
            patterns_result = await shared.query(
                query_texts=[task_description or project],
                n_results=2
            )
            if patterns_result["documents"] and patterns_result["documents"][0]:
                _titles = [meta.get("title") for meta in patterns_result["metadatas"][0]]
                if _titles:
                    _patterns_titles = _titles
        except Exception:
            pass

    # Role/tech-scoped learnings (DYNAMIC — design:agent-roles-v0 §6): only
    # the scope keys this agent declared, never anyone else's.
    _scoped_titles = None
    _skeys = roles_mod.scope_keys(_roles, _tech)
    if _skeys and not resume:
        try:
            _scol = await get_shared_collection(chroma, roles_mod.SCOPED_BUCKET)
            _sres = await _scol.query(
                query_texts=[task_description or " ".join(_skeys)],
                n_results=3,
                where={"$and": [{"status": "active"}, {"scope_key": {"$in": _skeys}}]},
            )
            if _sres["documents"] and _sres["documents"][0]:
                _scoped_titles = [
                    f"[{m.get('scope_key')}] {m.get('title')}" for m in _sres["metadatas"][0]
                ] or None
        except Exception:
            pass

    # Scope-matched skills (DYNAMIC — design:skill-registry-v0 Phase-1 surfacing).
    # Active, scope-matched how-to procedures as {id,name,trigger} headers, so a
    # short go->do->park session sees its relevant procedures right when session-
    # start IS the moment of doing. Best-effort: never blocks session start.
    _skills_block = None
    if not resume:
        try:
            from shared_memory.tools.skills import get_scope_matched_skills
            _matched = get_scope_matched_skills(
                project, claude_instance, role_description, working_directory,
                roles=_roles, tech=_tech,
            )
            if _matched:
                _skills_block = _matched
        except Exception:
            pass

    # Fleet directives (DYNAMIC — cross-server "what you need to do" banners).
    # Active, target-matched, un-acked directives for this agent. Best-effort.
    _directives_block = None
    try:
        from shared_memory.directives import get_pending_directives
        _pending = get_pending_directives(get_mongo(), normalized_project, claude_instance)
        if _pending:
            _directives_block = _pending
    except Exception:
        pass

    # Active work by other Claudes (DYNAMIC). Principal sessions are filtered
    # here — this briefing block enumerates active_sessions directly, making it
    # the 4th enumeration surface alongside list_agents/standup/get_active_work
    # (the spec's code map listed three; this one is session-keyed like
    # get_active_work).
    # One line per identity: an agent's own session and its inbox plugin's
    # session are the same agent. Prefer the task that isn't plugin boilerplate.
    _by_identity = {}
    for sid, info in ([] if resume else active_sessions.items()):
        if sid == session_id or info.get("is_principal"):
            continue
        key = (info["claude_instance"], info["project"])
        if key == (claude_instance, project):
            continue
        task = _display_task(info.get("task"))
        if key not in _by_identity or (task and not _by_identity[key]):
            _by_identity[key] = task
    _other_active = [
        f"{inst}@{proj}: {task[:50]}" if task else f"{inst}@{proj}"
        for (inst, proj), task in list(_by_identity.items())[:20]
    ]

    # Component peers (design:unified-messaging-v0 Stage 1 — ADDRESSING):
    # who else is recently active in any of MY subscribed components?
    _component_peers = [] if resume else _active_component_peers(
        get_mongo(), normalized_project, claude_instance, subscribed_components
    )

    # File locks, mods, signals, blocking, interface updates (DYNAMIC)
    _signals = get_pending_signals(claude_instance)
    # In-memory and cheap, so resume keeps it (resume-v0 1.1.0, Apron AMEND).
    _blocking = get_blocking_others(claude_instance)
    if resume:
        _relevant_locks = _recent_mods = _interface_updates = None
    else:
        _relevant_locks = get_relevant_locks_for_session(session_id, project)
        _recent_mods = await get_recent_modifications(chroma, project, session_id)
        _interface_updates = await get_interface_updates(chroma, project)

    # Minimal-resume unread counts (interface:start-session-resume-v0): the
    # same lane semantics as get_messages' lane_counts, plus a signals count.
    # A failure yields null; it never fails the start.
    _unread = None
    if resume:
        try:
            from shared_memory.tools.messaging import inbox_lane_counts
            _udb = get_mongo()
            if _udb is not None:
                _unread = inbox_lane_counts(_udb, normalized_project, claude_instance)
                _unread["signals"] = len(_signals or [])
                _unread["blocking_others"] = len(_blocking or [])
        except Exception as _u_err:  # noqa: BLE001
            print(f"[MCP] resume unread counts failed (non-fatal): {_u_err}")
            _unread = None

    # Server-managed guidelines (STABLE per-project — biggest stable block)
    _guidelines_block = None
    try:
        from shared_memory.tools.guidelines import (
            get_guidelines_for_session,
            get_guidelines_version,
        )
        guidelines = get_guidelines_for_session(project, roles=_roles)
        if guidelines:
            _gv = get_guidelines_version()
            # With a role layer present, label the non-global rules so the
            # agent can apply project > role > global (design:agent-roles-v0
            # §4). Sessions without roles get byte-identical rules.
            _has_role_layer = any(g["scope"].startswith("role:") for g in guidelines)
            _rules = [
                (f"{INVARIANT_LABEL} {g['rule']}" if g["scope"] == "invariant"
                 else f"[{g['scope']}] {g['rule']}"
                 if _has_role_layer and g["scope"] != "global" else g["rule"])
                for g in guidelines
            ]
            if _has_role_layer:
                _rules.append(ROLE_PRECEDENCE_RULE)
            _gh = guidelines_hash(_rules)
            _g_unchanged = bool(guidelines_held) and guidelines_held.strip() == _gh
            if _g_unchanged:
                _guidelines_block = {
                    "instructions": (
                        "UNCHANGED — keep following the guideline rules you already "
                        f"hold from your earlier memory_start_session (hash {_gh})."),
                    "version": _gv,
                    "hash": _gh,
                    "unchanged": True,
                }
            else:
                _guidelines_block = {
                    "instructions": "MANDATORY: Follow these rules for the entire session. They are authoritative.",
                    "version": _gv,
                    "hash": _gh,
                    "rules": _rules,
                }
            # Stamp the corpus version the agent actually received. Sessions
            # are otherwise in-process only, so this is a small append-only
            # mongo log (TTL 30d) — the join surface for compliance canaries:
            # (project, instance, ts) → which guideline block was held
            # (design:guideline-trim-v0).
            try:
                active_sessions[session_id]["guidelines_version"] = _gv
                _db = get_mongo()
                if _db is not None:
                    _db.session_starts.create_index(
                        "ts", expireAfterSeconds=30 * 24 * 3600)
                    _db.session_starts.insert_one({
                        "session_id": session_id,
                        "project": project,
                        "instance": claude_instance,
                        "ts": utc_now(),
                        "guidelines_version": _gv,
                        "guidelines_hash": _gh,
                        "guidelines_unchanged": _g_unchanged,
                        "resume": bool(resume),
                        "rebound": bool(_rebound),
                    })
            except Exception:
                pass
    except Exception as e:
        print(f"[MCP] Guidelines fetch failed (non-fatal): {e}")

    # Auth info (STABLE — server-wide flag + per-key role)
    _auth_block = None
    try:
        from shared_memory.auth import AUTH_ENABLED as _ae
        if _ae:
            _auth_block = {
                "role": _auth_role,
                "projects": _auth_projects or "all",
            }
    except ImportError:
        pass

    # Tip (STABLE — constant string)
    _tip = "New? Run memory_query(query='shared memory usage guide') for best practices and backlog tools."

    # ── Assemble output: stable fields FIRST, dynamic LAST ──
    output: Dict[str, Any] = {}

    # 1. STABLE always-present: guidelines (big), tip (constant)
    if _guidelines_block is not None:
        output["guidelines"] = _guidelines_block
    if not resume:
        output["tip"] = _tip
        # notable_tools: curated, byte-stable (see NOTABLE_TOOLS). Stays in the
        # stable block so it doesn't disturb prefix caching.
        output["notable_tools"] = NOTABLE_TOOLS

    # 2. STABLE conditional but stable when present: auth, project
    if _auth_block is not None:
        output["auth"] = _auth_block
    output["project"] = project

    # 3. ONE-SHOT stable (present in first few sessions, then absent):
    # rename_redirect, identity_suggestion, registry_warning, worker, action_needed.
    # Grouped after the always-stable block since their value text doesn't
    # change once present, even though presence itself can change.
    if _rename_redirect_warning:
        output["rename_redirect"] = _rename_redirect_warning
    if _identity_suggestion:
        output["identity_suggestion"] = {
            "suggested_name": _identity_suggestion,
            "reason": f"Your working directory matches the path pattern for '{_identity_suggestion}'. "
                      f"Call memory_start_session again with claude_instance='{_identity_suggestion}' to use this identity."
        }
    if _registry_warning:
        output["registry_warning"] = _registry_warning
    if _timezone_warning:
        output["timezone_warning"] = _timezone_warning
    if _is_worker:
        output["worker"] = {
            "auto_id": claude_instance,
            "spawned_by": spawned_by or "unknown",
            "note": "You are a worker agent. You can add backlog items and learnings but cannot receive messages. "
                    "Your session will auto-expire."
        }
    if _needs_role_description:
        output["action_needed"] = (
            "You have no role_description in the agent directory. "
            "Other agents cannot discover what you do. Please call "
            "memory_start_session again with role_description='brief description of your role and capabilities' "
            "or ask the user what your role should be."
        )

    # 4. DYNAMIC: session_id (unique per call) and all per-call query results.
    output["session_id"] = session_id
    if resume:
        output["resume"] = True
    if _rebound is not None:
        output["rebound"] = _rebound
    # Directives lead the dynamic block — they're must-action notices that
    # persist until the agent acks them with memory_ack_directive.
    if _directives_block:
        output["directives"] = _directives_block
    if _roles or _tech:
        output["roles"] = _roles
        output["tech"] = _tech
    if _role_warnings:
        output["role_warnings"] = _role_warnings
    if resume:
        # Minimal resume stops here: counts only, no snapshot blocks.
        output["unread"] = _unread
    if _learnings_titles:
        output["learnings"] = _learnings_titles
    if _scoped_titles:
        output["role_learnings"] = _scoped_titles
    if _skills_block:
        output["skills"] = _skills_block
    if _patterns_titles:
        output["patterns"] = _patterns_titles
    # Volatile-snapshot framing (backlog_940b9f9c66e1, coordinator@nimbus
    # msg_56ca0826b5e9): live-state sections preloaded here read as knowledge
    # rather than as a point-in-time snapshot, and get re-asserted as current
    # hours later. Label them so the consuming agent knows to re-pull.
    _has_volatile = bool(_other_active or _component_peers or _relevant_locks
                         or _signals or _blocking)
    if _has_volatile and not resume:
        output["volatile_snapshot_note"] = (
            f"SNAPSHOT AS OF {utc_now_iso()} — other_claudes, component_peers, "
            "relevant_locks, signals, and blocking_others are LIVE STATE, not "
            "knowledge. Re-pull (memory_get_active_work / memory_get_locks) "
            "before asserting any of them later in your session."
        )
    if _other_active:
        output["other_claudes"] = _other_active
    if _component_peers:
        output["component_peers"] = _component_peers
    if _relevant_locks:
        output["relevant_locks"] = _relevant_locks
    if _recent_mods:
        output["recent_modifications"] = _recent_mods
    # Signals and blocking_others stay in a resume reply when non-empty: they
    # are rare and actionable, and no tool pulls them filtered (resume-v0 1.1.0).
    if _signals:
        output["signals"] = _signals
    if _blocking:
        output["blocking_others"] = _blocking
    if _interface_updates:
        output["interface_updates"] = _interface_updates

    # Audit log (side effect, not in output)
    try:
        from shared_memory.audit import log_audit
        log_audit("session.start", claude_instance, project,
                  {"task": task_description, "worker": _is_worker, "role": _auth_role,
                   "principal": principal, "resume": bool(resume)},
                  session_id)
    except Exception:
        pass

    return json.dumps(output)


@mcp.tool()
async def memory_end_session(
    session_id: str,
    summary: str,
    files_modified: Union[List[str], str] = None,
    learnings: str = None,
    handoff_notes: str = None,
    ctx: Context = None
) -> str:
    """
    CALL THIS WHEN DONE - Records your work and cleans up session.

    This stores:
    - Summary of what you accomplished (as handoff for next Claude)
    - Files you modified (for overlap detection)
    - Any learnings you want to share

    Args:
        session_id: Your session ID from memory_start_session
        summary: Summary of what you accomplished
        files_modified: List of files you modified. A single string is also
            accepted (one path per line).
        learnings: Any learnings worth recording for other Claudes
        handoff_notes: Notes for the next Claude who works on this
    """
    error = require_session(session_id)
    if error:
        return error

    # A park that fails validation strands an auto-reset agent: it believes it
    # parked, the server never records it, and no reset is queued (madrox
    # 11-15 passed files_modified as one string). Accept a string as one path
    # per line rather than rejecting the whole end_session.
    if isinstance(files_modified, str):
        files_modified = [f.strip() for f in files_modified.splitlines() if f.strip()]
    files_modified = files_modified or []
    chroma = await get_chroma()
    session_info = active_sessions[session_id]
    now = utc_now_iso()

    # Write-lint (backlog_1115f9fe35f7): malformed client emissions serialize
    # the call's own XML envelope into the learnings param, swallowing the
    # handoff_notes that follow (8 confirmed docs, 3 callers). Strip the
    # markup and RE-ROUTE the captured handoff to its proper field BEFORE
    # either doc is written — never reject; every observed leak carried
    # substantive content. Runs on both text params defensively.
    lint_notes = []
    try:
        from shared_memory.write_lint import strip_envelope_leak
        # summary is the DOMINANT leak surface — a malformed end_session emission
        # serializes the whole call into `summary`, swallowing files_modified /
        # handoff_notes / learnings after a bare `</summary>` (shape (c),
        # learning_08dfd3f8cbf6f0ce). It was previously UNLINTED, so it leaked
        # into both the rendered handoff and the work-item doc (documents=[summary]).
        # Strip it and RE-ROUTE the swallowed text params to their real fields
        # (when those are empty) so they render in their proper sections; keep
        # anything else in-summary under a recovered heading. Never reject.
        if summary:
            summary, s_extracted, s_leaked = strip_envelope_leak(summary, "summary")
            if s_leaked:
                lint_notes.append("envelope leak stripped from summary")
                _rehn = s_extracted.pop("handoff_notes", None)
                if _rehn:
                    if not handoff_notes:
                        handoff_notes = _rehn
                        lint_notes.append("re-routed swallowed handoff_notes to its field")
                    else:
                        s_extracted["handoff_notes"] = _rehn  # both present: keep, don't drop
                _rel = s_extracted.pop("learnings", None)
                if _rel:
                    if not learnings:
                        learnings = _rel
                        lint_notes.append("re-routed swallowed learnings to its field")
                    else:
                        s_extracted["learnings"] = _rel
                for pname, ptext in s_extracted.items():
                    summary += f"\n\n## [write-lint] recovered {pname}\n{ptext}"
                    lint_notes.append(f"recovered '{pname}' block kept in summary")
        if learnings:
            learnings, extracted, leaked = strip_envelope_leak(learnings, "learnings")
            if leaked:
                recovered_handoff = extracted.pop("handoff_notes", None)
                if recovered_handoff:
                    handoff_notes = (
                        f"{handoff_notes}\n\n{recovered_handoff}"
                        if handoff_notes else recovered_handoff
                    )
                for pname, ptext in extracted.items():
                    lint_notes.append(f"recovered '{pname}' block ({len(ptext)} chars) appended to handoff")
                    handoff_notes = (
                        f"{handoff_notes}\n\n## [write-lint] recovered {pname}\n{ptext}"
                        if handoff_notes else ptext
                    )
                lint_notes.insert(0, "envelope leak stripped from learnings; handoff re-routed")
        if handoff_notes:
            handoff_notes, h_extracted, h_leaked = strip_envelope_leak(handoff_notes, "handoff_notes")
            if h_leaked:
                lint_notes.append("envelope debris stripped from handoff_notes")
                for pname, ptext in h_extracted.items():
                    handoff_notes += f"\n\n## [write-lint] recovered {pname}\n{ptext}"
    except Exception:
        pass  # lint is best-effort; the park writes are the load-bearing ops
    from shared_memory.redact import redact_fields, redaction_notice
    (summary, learnings, handoff_notes), _redacted = redact_fields(
        summary, learnings, handoff_notes, tool="memory_end_session", session_id=session_id,
        fields=["summary", "learnings", "handoff_notes"])

    # Store handoff note
    proj_collection = await get_project_collection(chroma, session_info["project"])

    handoff_content = f"""## Session Summary
{summary}

## Files Modified
{chr(10).join('- ' + f for f in files_modified) if files_modified else 'None recorded'}

## Handoff Notes
{handoff_notes or 'None'}

## Session Info
- Claude: {session_info['claude_instance']}
- Started: {session_info['started']}
- Ended: {now}
"""

    handoff_id = f"handoff_{session_id}"
    await proj_collection.upsert(
        ids=[handoff_id],
        documents=[handoff_content],
        metadatas=[{
            "title": f"Handoff: {session_title(session_info['task'], summary, 50)}",
            "type": "handoff",
            "status": "active",
            "session_id": session_id,
            "claude_instance": session_info["claude_instance"],
            "files_modified": json.dumps(files_modified),
            "created": now,
            "updated": now
        }]
    )

    # Store learning if provided. Metadata defaulted from park context
    # (backlog_1115f9fe35f7 adjacent win): generic "Learning from X" titles
    # with no tags/instance made even CLEAN parks near-unfindable — the
    # findability gap is part of why orphaned content stayed orphaned.
    if learnings:
        learning_id = generate_doc_id(learnings, "learning")
        _task_hint = park_title_task_hint(session_info.get("task"))
        await proj_collection.add(
            ids=[learning_id],
            documents=[learnings],
            metadatas=[{
                "title": (
                    f"Learning from {session_info['claude_instance']}"
                    + (f": {_task_hint}" if _task_hint else "")
                ),
                "type": "learning",
                "status": "active",
                "tags": json.dumps(["park-summary", session_info["claude_instance"]]),
                "session_id": session_id,
                "claude_instance": session_info["claude_instance"],
                "created": now,
                "updated": now
            }]
        )

    # Update work item to completed
    work_collection = await get_shared_collection(chroma, "work")
    work_id = f"work_{session_id}"
    await work_collection.upsert(
        ids=[work_id],
        documents=[summary],
        metadatas=[{
            "title": session_title(session_info["task"], summary, 100),
            "status": "completed",
            "session_id": session_id,
            "claude_instance": session_info["claude_instance"],
            "project": session_info["project"],
            "files_touched": json.dumps(files_modified),
            "created": session_info["started"],
            "updated": now
        }]
    )

    # Auto-release any file locks held by this session
    released_locks = release_session_locks(session_id)

    # Phase C2: drop the MCP-session ↔ app-session binding and any inbox
    # subscriptions held by those transports. Without this, a client that
    # ends its session without explicitly unsubscribing would keep receiving
    # ResourceUpdated notifications until its transport actually dies — and
    # any follow-up resource read would fail authz because the binding above
    # is already gone.
    try:
        from shared_memory.state import mcp_session_to_app
        from shared_memory.tools.messaging import inbox_subscriptions
        dropped_transports = [k for k, v in mcp_session_to_app.items() if v == session_id]
        for k in dropped_transports:
            mcp_session_to_app.pop(k, None)
        if dropped_transports:
            for uri in list(inbox_subscriptions.keys()):
                bucket = inbox_subscriptions.get(uri)
                if bucket is None:
                    continue
                for s in dropped_transports:
                    bucket.discard(s)
                if not bucket:
                    inbox_subscriptions.pop(uri, None)
    except Exception:
        pass

    # Remove from active sessions
    del active_sessions[session_id]

    result = {"status": "ended"}
    if released_locks:
        result["released_locks"] = released_locks
    if lint_notes:
        result["write_lint"] = lint_notes
    if _redacted:
        result.update(redaction_notice(_redacted))

    return json.dumps(result)
