# Changelog

All notable changes to `junto-memory` are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/); the server advertises its running
version via `memory_health` (`server_version`).

## [Unreleased]

## [1.47.0] - 2026-12-09

Everything merged from PR #20 to PR #54. **Upgrading from 1.43.x–1.46.x:** new indexes and collections are created automatically at boot or first use (`task_events` with a 7-day TTL on first event, `op_log` pointer indexes, the `agent_status`/`context_history` unique index moving to (project, instance), the role registry seed), with no manual step. The global guideline set changes once (invariant layer + "record what worked"), so agents see a new `guidelines.hash` one time.

### Added
- **State-spec pointer check** (interface:state-pointer-check-v0; idea from [orbit-spec](https://github.com/las-sal/orbit-spec): position is computed, never stated). When an agent reads its OWN `agent_state` spec, `memory_get_spec` adds `pointer_check`. It lists the ids cited in live sections (Current Task, Next Steps, Blockers, Open…/Waiting/Pending; learnings under Key Context) whose target moved after the spec was written: backlog closed or updated, reminder delivered or cancelled, a reply on the owner's own message, learning superseded, or no record. The check is advisory and never fails the read. Cross-project pointers are resolved through op_log, but only for projects the caller's key can see. Replay over 43 live state specs (219 pointers) found 4 changes, all real, at a mean of 18 ms per spec.
- op_log indexes `(op_type, ref.doc_id)` and `payload.in_response_to` (sparse), created at boot.
- **Knowledge versioning** (interface:knowledge-versioning-v0, for the nimbus rebuild). Tags `sys:old` / `sys:rebuild` / `sys:both` and `valid-until:<event>` are the source of truth.
  - `memory_query` and `memory_find_function` rows gain derived `applies_to` and `valid_until`. The keys are absent on untagged rows.
  - New tool `memory_update_tags(doc_id, add, remove)` for retro-tagging existing docs.
  - `memory_register_function(tags=...)`: omitting it on re-registration keeps the existing tags, and a list replaces them.
  - `memory_find_function(include_inactive=True)` returns archived/superseded refs flagged with `status` + `warning`. Rows now always carry `status`.
  - Retiring a version is the existing `memory_archive_by_tag(tag="sys:old")`.
- **Apron support.**
  - `memory_start_session(resume=true)` returns a minimal reply for per-task sessions (interface:start-session-resume-v0; #27, #29).
  - `rebind_session_id` reconnects to the same session instead of starting a new one (#42).
  - Task-boundary events: the `task_events` collection, the `notifications/junto/task` push for `task_signals=true` sessions, and `memory_task_events` catch-up (interface:junto-task-boundary-v0; #31).
  - The announce push carries `sent_by_human` (#36).
  - CLAUDE.md gains the envelope trust rules (#38).
- **Agent roles** (design:agent-roles-v0). A fixed role registry with role/tech scoping and an admin Roles tab (#24). The guideline write-time conflict check, `memory_guidelines` action `check` (#40). Skills export passes roles/tech (#41). Contrib templates resolve identity from the launcher env first (#43). `scripts/scoped_review.py` for the librarian (#44). pointer_check and unresolved_refs resolve role/tech-scoped learnings (#45).
- **Global-invariant guideline layer:** 3 code-shipped invariant rules that no project or role rule overrides (#39). The global guideline set also gains "record what worked" (#48).
- Recall hook: cue query mode + threshold override; the default is unchanged (#34, #35). The recall header is the content head (#25).
- `memory_define_spec`: an advisory `size_warning` on `state:*` specs over 20K chars (#47).
- **Project working mode** (interface:junto-project-working-mode-v0, project apron). `memory_project(action="set_mode", name, working_mode="team"|"coordinator")`, admin-gated like `set_stack`; unknown values are refused. `get` and every `list` row gain `working_mode` ("team" when unset) and `lead`: the agent a send to `coordinator` reaches (a live agent named `coordinator`, else the live alias holder; retired rows never count), or null. The lead is worked out at read time in one query for the whole list and is not stored. A label only in v0: routing, delivery and push don't change. Readers treat coordinator mode with no lead as team.

### Fixed
- Send dedupe keys on `in_response_to` (#23).
- Restart warnings push live (#26).
- `lane_counts.pending_fyi_oldest_age_hours` was always null (#28).
- Idle nudge: a stale context gauge counts as unknown (#30).
- Reminders set `expire_at` on materialization and use the live-send destructive regex (#32, #33).
- Seed: fleet_local global guidelines are not reported as orphans (#37).
- `memory_store`: `action_required` follows envelope-leak recovery, not redaction (#46).
- **Inbox subscribe keyed by the raw URI.** `_on_subscribe` authorized on the normalized project but stored the subscriber under the raw `inbox://` string; senders look up the normalized key. A client whose project had a hyphen or uppercase subscribed without error and then never got a push (`live_subscribers=0`). Both subscribe and unsubscribe now use `inbox_uri(project, agent)`. Agent names stay case-sensitive. Reported by juntoTom.
- **Delegated inference: the §6.4 leak-check backstop was promised but missing.** `complete_run` now runs the secret detector over every restricted-scope output. A hit drops the output (never stored or routed), marks the item `leak_check: blocked (<kinds>)`, and sends a LEAK CHECK task notice to `human:<JUNTO_OWNER_NAME>` and the task owner. Delegation notices (`send_notices`) now get the same secret redaction as `memory_send_message`; they used to skip it.
- **Scheduled reminders and delegation notices wrote no op_log row.** Only `memory_send_message` emitted `message.sent`. A reminder or delegation result cited by id looked like a bad id once its message aged out, and neither would replicate to a peer. Both paths now emit `message.sent` (best-effort, after the insert). Server-local system notices (restart warning, idle nudge, lapse digest, push alerts, auto-register, escheat) still don't, on purpose: they describe this server and must not replicate.
- **`memory_query(memory_types=[...])` returned nothing.** The where clause had two top-level keys (`status` + `type`), which Chroma rejects, so every collection scan failed into `scan_errors`. The keys are now wrapped in `$and`.
- `memory_end_session` accepts `files_modified` as a string (one path per line), not just a list. A string used to fail validation, so the park never reached the server and an auto-reset agent stayed stranded (madrox, 11-15).
- `memory_find_function` sorted by the relevance STRING, so "9%" outranked "85%".
- `memory_archive_by_tag` / `memory_restore_by_tag` silently skipped a collection that threw. They now return `status: partial` with `errors`, and they stamp `source_status` on the facets/claims rows, as `memory_change_status` already did.
- **Delegation daily digest printed the cursor range in arbitrary order.** `digest_due` read the day's `di_runs` with no sort, then printed the first and last `cursor_out` as before → after, so a digest could show a reversed range (e.g. 10811 → 10678). Runs are now sorted by `queued_at`. Found by the librarian's transcript check.
- Context gauge keyed by (project, instance), not instance alone (interface:context-self-report-v0 v0.3.0). Same-named agents in different projects (e.g. coordinator@nimbus / @apron) shared one `agent_status` row, so idle-park's min-context gate and the learning context stamps could read another project's context. `memory_report_context` items take an optional `project` (else the caller's own, else the only live session's project, else unresolved). `memory_get_agent_status` rows gain `project` and an optional `project` filter. The box reporter sends `JUNTO_PROJECT` when set. Boot migrates the unique indexes on `agent_status` and `context_history`.

## [1.46.1] - 2026-11-10

### Fixed
- **Facets and the claim cache are redacted at write.** A model-written `facets.claim` could quote a secret the doc body no longer showed (infra-team report). `learning_facets` claims and triggers and `learning_claims` now go through the redactor like every free-text writer.
- **Idle nudges no longer pile up.** Each new idle nudge supersedes the recipient's unread older ones, and nudges now expire after 48h like other info messages. Before, an agent with a closed terminal collected one per idle cycle (96 for one work-box agent) and got them all replayed at once on its next launch.
- **New redactor shape `quoted_secret`:** prose that quotes the value, such as `password "…"` or `secret is "…"`, with no `=` or `:`.

## [1.46.0] - 2026-11-10

### Changed
- **Unreviewed transcript-extractor rows rank lower** (Tom's 11-10 keep ruling). In `memory_query` they sort last within their relevance band; in `/recall` they take a 0.05 sort penalty. The reported score is unchanged, and a verified extractor row ranks normally.
- **`memory_define_spec` without `project` no longer forks a project spec.** If your own project already has an active spec with that name and there is no shared one, the call returns `error: spec_exists_in_project` naming the project. Pass `project=` to update it, or `force=True` to create a separate shared spec.
- **Transcript extractor** (`contrib/transcript-extract`): de-identifies by default (emails, IPs, phone numbers, uuids, long numeric ids; the prompt asks for roles instead of names); drops point-in-time records and status sentences; treats `memory_register_function` as already saved; checks the top 3 results for duplicates.

### Fixed
- **Redactor false positives.** Prose such as "Next pass:", "3 cases pass:" and "Bypass:" is no longer redacted unless a credential word or `user@host` comes just before it. `DB_PASS` and `db_pass` still redact. A time like "@16:02:" is no longer read as a `host:port` connection handle.

## [1.45.0] - 2026-11-05

### Added
- **Human web login** (Tom). `/admin`, `/backlog` and `/dashboard` now have a shared account widget (`/ui/account.js`). You log in with a username and password and stay logged in on that browser for 30 days, with no API key to paste. Accounts are created on the host only, never over the web: `docker exec -it mcp-rag-arch python -m shared_memory.ui_user add <name>`. The same CLI also has `passwd`, `list`, `disable` and `enable`.
- **Account menu.** It shows who you are and has log out, log out everywhere, change password, and API keys for owners. An owner can list keys (name, role, projects, last used), create one (the raw key is shown once, with a copy button) and revoke one. Existing keys can't be shown again, because only their sha256 is stored.
- **Security.** Passwords are hashed with stdlib scrypt. The session cookie is HttpOnly and SameSite=Strict, and only its sha256 is stored server-side (`ui_sessions`, TTL-expired). The user's role and scope are re-read on every request. A state-changing request made with the cookie needs an `X-Junto-UI: 1` header. There is no CORS, so another site cannot send it. Origin is logged, not enforced, because proxies and port forwards change it. Five failed logins lock a username for 15 minutes. Every `/ui` route refuses tunnel origins.

### Changed
- `admin_ui._auth` and `_lan_only` accept the login cookie as well as `Authorization: Bearer`. When both are present, the Bearer key wins. Under `JUNTO_REQUIRE_KEY`, server-wide reads need an unscoped login, the same rule as for keys. `/admin/api/whoami` gains `via` (`"session"` or `"key"`).
- The pages' own key boxes are replaced by the account widget. "Use an API key instead" is still in the login form, and the key is still kept per tab.
- **`/backlog` page hides closed items by default** (Tom). Closed means done, wont_do and duplicate. A "show completed" checkbox brings them back. It starts unticked on every load and isn't remembered. Picking a closed status in the Status filter shows those items regardless. The "Everything incl. done" view is gone, replaced by "Work + ideas".
- **`/backlog` page reads and edits in a right-hand pane** (Tom). The list stays on the left. Clicking a row opens the item beside it, and you can edit fields, edit text and comment there without leaving the list. j/k or ↑/↓ move through the list and Esc closes the pane. Before switching items, the page asks if there's unsaved text or a comment draft. Below 1000px wide it falls back to one view at a time.

## [1.44.0] - 2026-11-04

### Added
- **`/backlog` page.** A Jira-lite ticket view for humans (interface:backlog-ideas-comments-v0). It lists every project with filters and search. Open a ticket to edit its text and fields, comment on it, and create new items. It is LAN-only like `/admin`, and writes need an owner key (the same browser-tab key as `/admin`). Every read and write goes through the backlog tools under a principal session, so redaction, write-lint, op-log and tenant isolation are exactly what agents get.
- **`idea` backlog status** for brainstorm items. `memory_list_backlog` leaves ideas out unless you pass `include_ideas=true` or `status="idea"`, so agents don't pick them up as work. `memory_add_backlog_item(status="idea")` creates one.
- **Ticket comments.** `memory_update_backlog_item(comment=...)` adds one (redacted). `memory_get_by_id` on a `backlog_*` id now returns `comments` plus the item's status, priority, assignee, target version and creator. List rows carry `comment_count` when it's above zero. A comment from the page can notify the assignee.
- **`memory_update_backlog_item(tags=[...])`** replaces an item's tags.

### Changed
- **Backlog items and comments are never replicated to peers** (Tom). `backlog.added` and `backlog.updated` are still written to the local op-log for audit and restore, but `memory_sync_pull` leaves them out, and `memory_sync_push` rejects them with `local_only`. Comments have no op type at all. Before this, peer sync carried backlog items.

## [1.43.4] - 2026-11-04

### Fixed
- **No home defaults in shipped code.** `scripts/facets_backfill.py`: `JUNTO_ROUTER_STATUS_URL` no longer defaults to a home-LAN address. When it's unset, the GPU-yield check is skipped. `contrib/reranker/junto-reranker.service` now points at a generic `%h/junto-memory` checkout with an edit note. The transcript-extract docstring example uses placeholder project dirs. No server code changed. (Raised in the LVT v1.43.3 sync review.)
- **Test fixture credentials are obviously fake.** The redactor tests used realistic-looking fixtures (a NIMBUS key name, a staging user and private IPs). They now use FAKE/example values and `db.example.invalid`, and each line carries a `# nosemgrep` marker so secret scanners read them as fixtures. All values were checked against every current and rotated secret on sage: none overlap.

## [1.43.3] - 2026-11-04

### Fixed
- **`memory_query` no longer reports a rerank cut or a failed scan as "new territory".** With rerank on, short keyword or tag queries score near zero on every candidate. The tool used to answer "No matching memories found", which led the 11-04 librarian pass to report that no transcript-extract docs existed when 265 did. The empty response now carries `rerank_dropped: N` and says the result is not evidence of absence. A collection scan that raised an exception used to be swallowed silently. It is now logged and returned as `scan_errors` (on empty and non-empty results). Both fields are additive and appear only when non-zero.

## [1.43.2] - 2026-11-03

### Fixed
- **Redaction gaps.** Two shapes were stored in plaintext: `user @ host:PORT : secret` connection handles (new `conn_secret` kind; the port is required, so `agent@project: …` never matches) and assignment keys ending in `PASS` (`DB_X_PASS=`, `MYSQL_PASS=`, `pass:`). A bare upper-case `PASS:` stays untouched because it is a review/test verdict. A sweep of 7,279 stored messages found 4 real credentials in these shapes and no new false positives after the PASS exclusion.

## [1.43.1] - 2026-11-03

An off switch for transcript extraction, which is now **off by default**.

### Added
- **query_config `transcript_extract`** (bool, default **off**; server-wide or per project via `memory_admin query_set_config`). When off, `memory_record_learning` rejects writes tagged `transcript-extract` with `code: transcript_extract_disabled`.
- **`memory_health` → `features`**: `{"transcript_extract": bool}` (server default). This is an additive field.
- `contrib/transcript-extract` reads that field before any model call and exits if extraction is off. A per-project rejection skips the rest of that project. An unreachable server makes the run exit 2.

### Upgrade note
- A server that already runs the extractor must turn the flag on after upgrading: `memory_admin(action="query_set_config", key="transcript_extract", value=true)`. Otherwise the next run does nothing.

## [1.43.0] - 2026-11-02

Person notifications (`memory_notify`), more redaction detectors, and inference-router support for the model-backed features. Everything model-backed stays off unless configured. Shelf-life decay still ships OFF.

### Added
- **`memory_notify`** (`interface:human-notify-v0`), tool count 64 → 65. Junto can send a message to a person. Actions: `send` / `test` (redacted, capped at 3,000 chars, 20 per person per day, the same subject from the same sender deduped within 1h); `register` / `humans` (each person registers their own Gmail/Slack; changing someone else's needs a human or admin); `status`; `claim` / `report` (the runner protocol). New collection `notifications` (90-day TTL).
- **`contrib/notify-runner/`**: per-person delivery runner (cron or Task Scheduler, every minute) that sends through Claude Code's connectors with `claude -p`. Keeps one long-lived session per runner.
- **Redaction detectors**: `cli_secret` (the value after `--token` / `--password` / `--api-key` …; `$VAR` and short values are left alone) and `encoded_token` (`eyJ` + 60 or more base64 chars).
- **`redaction_events`**: one row per write that had something removed (kind, field, key name, length, never the value). TTL 365 days.
- **`scripts/memento_metrics.py`**: nightly snapshot plus report for the 1.42.0 features.
- **Claim gate / facets behind an inference router** (`design:sage-inference-router-v0`). New optional env vars: `JUNTO_CLAIM_GATE_API_KEY` (Bearer to the primary URL), `JUNTO_CLAIM_GATE_FALLBACK_URL` (one retry on connect error / 502 / 503), `JUNTO_CLAIM_GATE_REASONING` (judge reasoning_effort), `JUNTO_FACETS_TASK`. Calls carry `X-Infer-Task`.
- **Runner**: the `X-Infer-App` / `X-Infer-Task` headers, an optional `ollama_token_file`, and retries on 503 `no_capacity` (honours Retry-After, at most 120s, up to 5 tries).

### Changed
- **Shelf-life decay v2**: in `memory_query`, decay is now only a tiebreak within a relevance band. The band uses raw relevance, and a row past its half-life sinks to the bottom of its band. `/recall` is unchanged. The flag stays **off**.
- The nightly facets backfill uses the server's `JUNTO_CLAIM_GATE_EXTRACT_MODEL`, and defers when its model isn't loaded and no GPU has room (it reads router `/v1/status`; if that fails, it runs anyway).
- Transcript extractor: v2 prompt (skips what the session already saved; never writes retracted claims, point-in-time state or personal details); it now runs on Windows; it finds `claude` when run from cron.

### Fixed
- Notify runner: omits None args in `memory_notify` calls; a missing CLI is reported as a failed delivery instead of a crash.
- Docstrings that still named phi4 as the judge and claudeControl as the alert consumer.

## [1.42.0] - 2026-10-30

Four memory-quality features (the Memento comparison build order). Two of them change what agents see by default: secret redaction on write, and rejected docs dropping out of search. Shelf-life decay ships OFF.

### Added
- **Secret redaction on write** (`interface:secret-redaction-v0`). `memory_store`, `memory_record_learning`, `memory_define_spec`, the backlog writers, `memory_register_function`, `memory_end_session` and `memory_send_message` replace credentials with `[REDACTED:<kind>]` before anything is persisted. Covered: PEM keys, vendor tokens (Anthropic, OpenAI, AWS, GitHub, Slack, Google, Stripe), junto `smk_` keys, JWTs, URL passwords, Bearer values, and `password=`/`token:`-style assignments whose value looks like a credential. Responses gain `redacted` + `redacted_warning` only when something was removed. Writes are never rejected. The existing corpus is not rewritten.
- **Verification state + `memory_verify`** (`interface:verification-state-v0`). Docs can be marked `verified` / `rejected` / `unreviewed` (the default, no backfill), with an audit row in `verification_events`. Human, admin/owner and librarian sessions may verify; nobody but a human can verify their own doc. `memory_query` rows, `memory_get_by_id` and `/recall` snippets carry `verification`. Rejected docs leave search and recall (`include_inactive` shows them flagged). Verified docs lead their relevance band, and get +0.05 on the /recall sort. Tool count 63 → 64.
- **Shelf-life decay** (`interface:ranking-decay-v0`), behind the new `shelf_life_decay` query-config flag (default **off**). Half-lives: volatile learnings 21 days, unverified durable 90 days. Verified durable learnings and docs without facets never decay. Floor 0.2. Reported relevance/score stay raw; decayed rows carry `decay`.
- **`contrib/transcript-extract/`** (`design:transcript-extraction-v0`). Nightly, opt-in extraction of decision/explanation/resolution records from Claude Code transcripts into unreviewed learnings with provenance. Not scheduled by default.

### Fixed
- `memory_project update_agent` no longer writes `tier=named` when no tier is passed. Before, any role/purpose edit demoted an admin agent and removed it from the project's admins list. An invalid tier on update now errors.
- `persist_agent_aliases` accepts an alias equal to a **retired** agent's name, which is the retire-then-alias identity fold.

## [1.41.3] - 2026-10-28

A lean public tree: personal/home operations material is no longer shipped. Server behaviour is unchanged except one default (delegation runner hosts, below).

### Removed from the shipped tree (moved to the maintainer's private ops repo)
- `infra/sage/` (sage backup verify + alert units and scripts).
- `contrib/backup/sync-to-storm.sh` (offsite sync to the maintainer's receiver). Offsite copying of the `contrib/backup` archives is now left to the operator (AGENT_INSTALL step 8).
- `scripts/check_usage.py` (read a personal Claude credentials path).
- One-off/maintainer scripts: `weekend_wave_driver.sh`, `envelope_backfill.py`, `restore_oplog_backlog_20260807.py`, `validate_phase_1d/1f/1h.py`, `validate_token_opt_c.py`, `guideline_trim_flip.py` (superseded by `retire_orphan_globals.py`, which stays), `facets_bulk_prep.py`, `facets_wave_instructions.txt`, `librarian_review_prompt.txt`.
- Retrieval research harnesses: `embed_bakeoff.py`, `rerank_replay.py`, `lane_replay.py`, `retrieval_eval.py`, `chunk_index.py`.
- `docs/workjunto-pilot-setup.md` (organisation-specific pilot guide).
- `data/` is no longer tracked (wave outputs/ledgers derived from knowledge-base content) and is now in `.gitignore`.
- Docs no longer name the maintainer's or the work deployment's hosts/IPs (`junto-server`, `<tailnet-ip>` placeholders).

### Security
- **Removed a real credential from the tree:** `contrib/test/inbox_resource_smoke.py` and `contrib/test/mcp_stress_harness.py` carried the maintainer's live MongoDB password as an env-var fallback (since 2026-04-26). Both now require `MONGO_PASSWORD` and exit if it is unset. The value remains in git history: treat it as exposed and rotate it (MongoDB was bound to 127.0.0.1 only, which limits but does not remove the exposure).
- `contrib/runner/junto-runner.py` and `contrib/local-inference/li.py` only pass **http/https** URLs to `urlopen` (a configurable URL could otherwise be `file://`; Semgrep dynamic-urllib-use-detected). The runner's `server` and `ollama` config keys are now **required** (no localhost default).

### Changed
- **Delegation: new connections no longer default to runner host `sage`.** The default runner hosts for `request_connection` come from `JUNTO_DEFAULT_RUNNER_HOSTS` (comma list). Unset = none: assign hosts in /admin before activating. Set `JUNTO_DEFAULT_RUNNER_HOSTS=<your runner host>` to keep the old one-step flow.

## [1.41.2] - 2026-10-28

### Changed
- **No home-network defaults in the shipped tree.** Nothing in `src/` changed, so server behaviour is unchanged. Every endpoint that used to fall back to the maintainer's LAN now comes from an env var or argument, and the tool stops with a clear message when it is unset:
  - `docker-compose.yml`: **`JUNTO_MCP_LAN_IP` is now required** (no default; it used to fall back to the maintainer's home LAN IP and gave other hosts a confusing bind error). Compose stops with "set JUNTO_MCP_LAN_IP in .env". Deployments that already set it (e.g. the work box) are unaffected. Comments no longer name home hosts.
  - `contrib/local-inference/li.py`: `--url` or **`JUNTO_OLLAMA_URL`** (`DEFAULT_URL` removed).
  - `scripts/retrieval_eval.py`, `lane_replay.py`, `rerank_replay.py`, `embed_bakeoff.py` (maintainer research scripts): **`JUNTO_OLLAMA_URL`**, checked only when an Ollama call is made. `rerank_replay.py` also reads `JUNTO_RERANK_URL` (default `http://127.0.0.1:8091`, localhost).
  - `scripts/chunk_index.py`: **`JUNTO_EMBED_URL`** is required for `status`/`sync` (it used to `setdefault` a home address).
  - `contrib/backup/sync-to-storm.sh`, `infra/sage/junto-backup/junto-backup-verify.sh`: **`OFFSITE_HOST`** (legacy alias `STORM_HOST`), from the environment or `~/.config/junto-backup/offsite.env` (override the path with `JUNTO_OFFSITE_ENV`). Missing → exit 2. sage keeps working through that file.
  - `contrib/test/{supervisor_pattern_validate,transport_loss_repro}.py`: usage examples say `<peer-host>` (both already required env).
  - `contrib/context-report/junto-context-report.py` docstring: `<server-host>`.
  - Tests: fixture hosts are RFC 5737 documentation addresses (`192.0.2.x`).
  - `.env.example` placeholder `JUNTO_MCP_LAN_IP=192.0.2.10`, plus a "Host-side tools" section. The README gains the matching table.

## [1.41.1] - 2026-10-28

### Security
- **Server-wide HTTP views need an unscoped key under `JUNTO_REQUIRE_KEY`** (`interface:project-scope-enforcement-v0` R7). `/dashboard/api/{sessions,agents,messages,backlog}` and `/hook/compact-log/stats` had NO auth at all, even under `JUNTO_REQUIRE_KEY`. Any peer on the network could read every project's sessions, agents, backlog and the last 30 messages (200-char previews) with no key. v1.34 has the same gap.
  - These routes and every `/admin/api/*` read route now share one gate (`admin_ui._lan_only`): tunnel origin → 403. Under `JUNTO_REQUIRE_KEY`: no key or an invalid key → 401, a **project-scoped key → 403** (these views span every project), any unscoped key → allowed.
  - `POST /hook/compact-log` (a caller-owned write) takes any valid key under `JUNTO_REQUIRE_KEY`.
  - The `/admin` HTML shell now checks the tunnel origin only (`_tunnel_only`). A browser navigation cannot send a Bearer header, so 1.40's key gate made the admin page unloadable on keyed servers. The page sends the key on its API calls.
  - `/dashboard` gains a key box (sessionStorage `junto_admin_key`, shared with `/admin`) and sends it as a Bearer header. A 401/403 says the server needs an unscoped key.
- With `JUNTO_REQUIRE_KEY` off (e.g. home LAN soft-auth), nothing changes.

## [1.41.0] - 2026-10-28

### Security
- **Tenant isolation for project-scoped API keys** (`interface:project-scope-enforcement-v0`, backlog_8cd9708f4ad2). A key scoped to [alpha] could read and write project beta by passing `project="beta"` on most tools. Project checks were opt-in per tool and only `memory_store` / `memory_record_learning` / skills had one. Found in the 2026-10-28 work-upgrade rehearsal; v1.34 has it too.
  - New MCP-layer wrapper (`project_scope.py`, between session_alias and idle_park in `app.py`): any `project` / `projects` argument outside the key's projects is rejected with `ERROR: Tenant isolation: …` (`isError=True`).
  - Exempt on purpose: `memory_send_message` (cross-project messaging), `memory_start_session`, `memory_get_messages`, `memory_admin`.
  - "All projects" listings filter to the key's projects plus shared: list_backlog, list_specs, search_global, get_active_work (sessions, work items, blocked agents, signals), list_agents, get_agent_status, list_alerts, get_emission_stats, get_locks, archive/restore_by_tag, enrichment queue. `memory_list_projects` (session-less) scopes by the Bearer key; under `JUNTO_REQUIRE_KEY` a keyless caller sees shared only.
  - Doc-id lookups (get_by_id, backlog update/complete/batch, enrich_function, skills by id) treat another project's doc as not found. change_status's locate-on-miss no longer reveals it.
  - New helpers in `auth.py`: `scoped_projects`, `project_allowed`, `collection_allowed`, `tenant_isolation_error`.
- Who is affected: only sessions whose key carries a `projects` list (`MCP_AUTH_ENABLED=true`). Unscoped keys, keyless soft-auth sessions and auth-disabled servers behave exactly as before.

### Docs
- `.env.example` now documents every env var the server reads (28 were missing), grouped by area, with code defaults: auth (`JUNTO_REQUIRE_KEY`, `JUNTO_TUNNEL_REQUIRES_KEY`), deployment, sessions/SSE, messaging, identity lifecycle, privacy (`JUNTO_LOG_QUERY_TEXT`), optional local inference (rerank, claim gate, facets, chunk index), librarian webhook, sync engine, diagnostics.
- README:
  - new sections: **Action Lapse**, **Optional Local Inference** (reranker / write-time contradiction check / facets: what each needs, how to turn it on, fail-open), **Ambient Recall (`/recall`)**, **Auth modes** (soft-auth vs `JUNTO_REQUIRE_KEY`);
  - the idle-park section now covers policy text, per-agent `timezone=`, the DAY/NIGHT line and context self-report;
  - the Optional Variables table gains the new vars;
  - `user` role added to the role table;
  - stale MONGO_PORT and "DB ports exposed" notes fixed;
  - roadmap updated.
- `docs/junto-complete-reference.md`: session persistence (sessions no longer "in-memory only"), idle nudge + time zone, REQUIRE_KEY side effects, rerank relevance note, server env pointers.

## [1.40.0] - 2026-10-27

### Upgrading from an older build (read first — e.g. the June `0e2a7ce` / 1.34 work box)
- **Chroma 1.2.4 → 1.5.9 is a ONE-WAY on-disk migration** (0121f14; `chromadb==1.5.9`
  client pin in requirements.txt). Before the first boot:
  - stop the stack;
  - cold-copy the `chroma-persistent` and Mongo volumes;
  - rehearse on a copy.
  There is no downgrade without the old files.
- **Global guidelines reseed on boot.** The code set is now the 13 `trim_*` rules plus
  `session_length_discipline`. The seed never deletes, so the old globals stay active
  next to the new ones. Retire them with `scripts/retire_orphan_globals.py`. It defaults to
  a dry run and takes `--execute`, `--keep a,b` and `--rollback`. It works before or after
  boot and archives what it retires. Don't use the older `guideline_trim_flip.py` for
  upgrades: it inserts July-era rule text. `memory_guidelines` refuses global-scope edits
  (321808d), and guideline identity is now `(name, scope)` (91eae5d, unique index).
- **Removed tools:** the six `memory_autopilot_*` tools. The `agent_autopilot` /
  `autopilot_events` collections are dropped at boot (8591fd2, design:autopilot-removal-v0).
- **`memory_db` writes now COMMIT** (5995cee). They were silently rolled back before.
  Audit `read_only:false` handles.
- **Defaults that are ON:**
  - idle→park nudge after 50 min (`idle_park_minutes`);
  - action-message lapse after 30 days (`action_lapse_days`). The first sweep runs
    ~5 min after boot and sends one digest per agent;
  - session persistence across restarts (`JUNTO_SESSION_PERSIST`);
  - 6 h idle expiry for sessions without a live inbox subscription.
- **`/health` returns 503 without a writable Mongo primary** (d6508d7). Watchdogs act on it.
- **Stricter calls:**
  - sending to an unknown recipient errors (d1061ee);
  - case-variant spec names are refused (ff3795f);
  - `memory_guidelines set` without a scope on an ambiguous name is refused.
- **Compose:**
  - Mongo `ulimits nofile 64000`;
  - `extra_hosts host.docker.internal:host-gateway`;
  - `JUNTO_MCP_LAN_IP` still defaults to the home IP, so re-apply local binds.
- **Optional, off unless configured:** claim gate / facets / chunk index / rerank / delegation
  runner (need Ollama or the reranker service). New env vars, all optional:
  `JUNTO_CLAIM_GATE_*`, `JUNTO_FACETS_ENABLED`, `JUNTO_EMBED_URL`,
  `JUNTO_CHUNK_SWEEP_SECONDS`, `JUNTO_RERANK_URL`, `JUNTO_VAULT_KEY`,
  `JUNTO_PENDING_REAP_*`, `JUNTO_SESSION_IDLE_HOURS`.
- **Home-only pieces, not for other deployments:** `infra/sage/*`, `contrib/backup/sync-to-storm.sh`,
  the default IPs in `contrib/local-inference/li.py` and `contrib/reranker`, and the
  `coordinator` directive banner.

### Security / hardening (this release)
- **Admin dashboard READ routes require a valid key when `JUNTO_REQUIRE_KEY=true`.** On a
  network without a tunnel header (Tailscale-only), origin trust let any peer read
  project, agent and settings data with no key. Writes were already owner-only.
- **Chunk-index sweep is gated on the feature:** each 15-min pass is skipped unless some
  `query_config` scope has `chunk_index` on. Before, it polled the embedder regardless,
  and embedded every collection if anything answered.
- **Code-seeded shared `parking` skill**, insert-if-absent (never overwrites a local edit).
  The global rules point every agent at `memory_get_skill("parking")`, which didn't exist
  on a fresh or isolated server.

### Added (this release, for multi-site / API-billed deployments)
- **Per-agent time zone for the idle nudge.**
  - Set it with `memory_start_session(timezone="America/Denver")`, persisted on agent_directory. An invalid zone is reported in `timezone_warning`.
  - Fallbacks: push_control `idle_park_timezone` (project, then server default), then America/Chicago.
  - Every nudge now ends with `Your local time: HH:MM (zone) — DAY|NIGHT`, so idle policies no longer need a hardcoded `TZ=... date`.
- **Server-default idle policy:** push_control `idle_park_policy`. Its text goes into the nudge for any project without its own `park_on_idle_nudge` guideline, so a server with many projects sets it once.
- **Self-report context on keyed servers:** with `JUNTO_REQUIRE_KEY` on, a non-owner/admin `memory_report_context` call may only report its own instance; others land in `skipped`. This is the server half of interface:context-self-report-v0, where the junto-inbox plugin reports its own agent's context on any OS.
- **`JUNTO_LOG_QUERY_TEXT=false`** stops storing query/prompt text in `query_events` / `recall_events`. The ids/scores rows are kept for metrics. Default true.

### Previously undocumented (shipped between 1.34 and this release)
- Retrieval:
  - chunk index on arctic-embed2 (d777671, cf703c6, 932ae57, 715c07e, 37e3c05);
  - lexical lane for exact-term hits (419bdf1);
  - cross-encoder rerank (78b1951; default `rerank_min` 0.05, 32be3ee);
  - query/recall event logging for evals (9153dc2; `query_events` / `recall_events`
    keep query text 90 days).
- Recall: the `/recall` endpoint and its gates (9c530c8, 801e273, 1802eea, d901c27), plus the
  prompt hook (fbb8b79). Facets on learnings (b2ea77f…). Write-time contradiction claim
  gate (94c759a, 73a4f29, b42f496).
- Sessions:
  - session persistence (6e69e7e);
  - `guidelines_held` on start_session (010f2dd);
  - one roster line per agent, and plugin boilerplate no longer titles work items
    (a77a086, 9c24e0d);
  - no idle-expiry while the agent's own plugin is subscribed (8e7ffee);
  - orphaned-session delivery fixes (1b0cba8);
  - `junto_session` alias for clients that strip `session_id` (251c8f7).
- Identity:
  - lifecycle phases A/B/C (7bbaea2, 862d981, 3956949);
  - escheat of stale app identities (4afe4f6);
  - role_description write-through (63af082);
  - owner/admin role bypass for roster actions (6c22f86).
- Specs and skills:
  - `transfer_spec` (449a12a, 7a82612);
  - skills registry and `/export-skills` (a417e5a, 0ce7e8a, 98b175b, 6ee07fc);
  - directives (eea6a3c);
  - state-spec write guard and standing-rule detection (43c9733, 8da96f9).
- Messaging:
  - push-all-info (4cea043);
  - alias fail-loud (d1061ee);
  - blocker lane count (dac0e26).
- Fixes:
  - backlog same-project move no longer deletes the item (316b351);
  - Mongo credentials are URL-escaped (304911c);
  - `archive_by_tag` records the real previous status (04cff77);
  - `get_by_id` accepts id prefixes and message ids (1c324e9);
  - `memory_db` audit trail (0c537a4);
  - backup consistency and offsite fixes (d78badb, 026b880, 151a845).
- Guideline trim from 15 rules to 2 + 13 `trim_*` (f7b4cdf, 77832eb, 9db9170, 7cf1a9e).

### Added
- **Separate model for claim extraction + facets.** `JUNTO_CLAIM_GATE_EXTRACT_MODEL`
  (claim EXTRACT, operation, shelf_life, trigger) and
  `JUNTO_CLAIM_GATE_EXTRACT_REASONING` (sent as `reasoning_effort`, e.g. `none`
  for thinking models). The contradiction judge stays on
  `JUNTO_CLAIM_GATE_MODEL`. Both unset = unchanged behavior. Basis: n=150
  bake-off 2026-10-27 (learning_85ee50137127e19c).

### Fixed
- **Agents that keep working after parking get idle nudges again.** An agent
  woken while parked usually works on the inbox plugin's session and never calls
  `memory_start_session`, so the parked flag stuck and its idle timer never armed
  (nimbus server-team/billing-team sat at ~700K all night on 2026-10-26). Real
  work while parked (`memory_update_work`, `memory_lock_files`, spec/learning/
  backlog writes, …: `idle_park.UNPARK_TOOLS`) now unparks the agent and arms the
  timer. Reads, acks and `memory_send_message` still don't, so answering one
  message while parked doesn't earn a nudge.

### Changed
- **Auto-reset agents get a direct "park now" nudge.** An agent listed in
  `idle_park_autoreset` is told to park now, shown its reported context size, and
  told the box will /clear + go it after it parks. This overrides the project's
  idle-policy text (e.g. nimbus keep-alive), because the reset only fires on a
  park that follows the nudge. The body still starts with "Idle" for the reset
  gate's anchor (Tom, 2026-10-17).
- **Parked agents are no longer nudged.** After `memory_end_session`, the agent's
  tool calls (including its still-attached inbox plugin's) don't arm an idle timer
  until the agent starts a new session itself; a plugin rebind doesn't count.
  Before this a parked agent was re-armed by its plugin and nudged every ~2h onto
  an expired cache, rebuilding its whole context to reply "still parked"
  (coordinator@nimbus, msg_9684a5d90e59).
- **Idle-park nudge skips agents that already armed a wake.** No nudge while the
  agent has its own pending reminder due within 60 min (e.g. a nimbus keep-alive).
  Before this the 50-min nudge always landed ahead of a +55m keep-alive and reset
  its count, so the chain never timed out and idle agents kept themselves awake for
  hours (learning_222e630bf8b35d24).
- **Idle-park nudge follows the project's idle policy.** The nudge no longer says
  "park now". Its subject is neutral, and a project with an active project-scoped
  guideline `park_on_idle_nudge` gets that guideline's live text in the body
  instead of the default park-at-a-clean-stop advice. Agents with a stale cached
  copy of the guideline still act on the current rule (coordinator@nimbus,
  msg_9f1cf850e7d6).

### Added
- **Local-model delegation** (interface:delegated-inference-v0 1.5.1; README →
  "Local-Model Delegation"). Agents own tasks that run on a local Ollama model:
  `memory_delegate` creates one (connection/scope, instructions, JSON output schema,
  routes, optional schedule and canaries; no schedule = one-off), `memory_schedule`
  manages them (edit is versioned; pause/resume/delete/run_now/history/runs/approve),
  `memory_job` reads one run, `memory_runners` lists runners and connections. The server
  schedules runs and applies routes (`notify` / daily `digest` / `drop`); the model never
  acts. Default model `gpt-oss:20b` (resisted the injection tests). Canaries run daily and
  after any edit to instructions, schema, model or source.
- **Connections + secret vault.** Agents request a connection (imap, mcp, file, inline,
  gmail); the operator activates it in `/admin` by pasting the secret. Secrets are stored
  encrypted under the new **`JUNTO_VAULT_KEY`** env var and sealed per claim to the
  runner's X25519 key. Revoke cancels queued runs; every change is audited.
- **Runner** `contrib/runner/junto-runner.py` + systemd user unit: generic adapters
  (inline, imap read-only, file, mcp source + read-only tools), Ollama structured output,
  LAN-only `/runner/api/*`. `cryptography` is now a pinned direct dependency.
- **Admin web UI** at `/admin` (LAN-only; edits need an owner key): Overview, Settings
  (code default vs. server value, per project), Agents, Alerts (ack), Local tasks, Connections
  (+ audit), Change log.
- **Context history**: gauge readings sampled into `context_history` (10-min buckets,
  90-day TTL); `record_learning` / `change_status` stamp the author's context fill.
- **Action lapse** (design:action-lapse-v0): action messages unanswered for
  `action_lapse_days` (default 30) and answered-but-never-closed tasks/blockers after
  `action_lapse_responded_days` (default 7) leave the action lane (not deleted). Send
  responses add `size_hint` and `possible_parent`; recall rows gain `age_days`.
- `contrib/context-report/junto-context-report.py`: box-agnostic reporter for
  `memory_report_context`, including the idle-park auto-reset gate.
- **Idle-park auto-reset** (design:idle-park-autoreset-v0, phase 2 of the nudge). An agent
  that ends its session while its idle timer is in the nudged state, and is listed in the
  new push-control key `idle_park_autoreset` (comma-separated, opt-in), gets a pending
  `idle_park_resets` doc (one per agent; expires after 6h). `memory_report_context` now
  returns `resets` (pending resets for the agents in that call's reports) and accepts
  `reset_results` ([{reset_id, outcome: done|failed|deferred, detail}]). The per-box
  reporter runs a tmux safe-inject gate (no recent keypress, park banner after the last
  prompt, not busy, no dialog, empty input) and types `/clear` + `go`. Additive: old
  reporters ignore `resets`, so their agents keep nudge-only behaviour.
- **Idle→park nudge** (`src/shared_memory/idle_park.py`). After `idle_park_minutes`
  (default **50**, under the ~60-min prompt-cache TTL) with no real tool call from an
  agent name, the server pushes that agent one `is_system_notice` message
  (`system_notice_kind="idle_park_nudge"`) telling it to park if it's at a clean stop.
  One timer per (project, agent); inbox-plugin background calls (heartbeat, health,
  start_session, emission stats) and `memory_report_context` don't reset it;
  `memory_end_session` disarms it; it fires once per idle period. Only agents whose
  reported context (`memory_report_context` gauge) is at least `idle_park_min_context`
  (default 200K) are nudged; agents with no report are still nudged. New push-control
  config keys `idle_park_minutes` (0 disables), `idle_park_optout` (comma-separated
  agent names) and `idle_park_min_context`, set via `memory_admin push_control_set_config`.

### Fixed
- **Runner 0.4.2:** a gpt-oss reply cut at the cap is retried once at low reasoning effort
  (a phishing canary reasoned past 8,192 tokens); `low_effort_retries` in run evidence.
- **Idle-park nudge no longer fires mid-conversation.** The idle timer counted only junto
  tool calls, so turns spent talking to the user (research, explanation) looked idle and
  coordinator@nimbus was nudged into parking while Tom was working with it. The context
  reporter's `written_at` (stamped by the statusline once per turn) now also resets an
  agent's timer (`idle_park.note_turn`). It never arms a timer, and renders inside the
  nudge's 10-min grace (the agent answering the nudge) don't count. No client change.
- **Runner 0.5.0: parallel runs.** New config `workers` (default 1; sage runs 3): that
  many claim loops share one runner key, and the server's atomic claim keeps them apart.
  Ollama already served 3 requests per model, so the serial runner was the bottleneck
  (measured 1.5x same-model, 2.5x across models on sage's two GPUs). Models bigger than
  `exclusive_model_gb` (default 24, by Ollama's on-disk size, e.g. qwen2.5:72b) run alone,
  so they don't evict the resident models; a waiting exclusive run holds back new runs
  so it can't starve. A server outage no longer kills the runner process; each loop
  logs and retries.
- **Runner 0.4.1:** 0.4.0's 2,048-token reply cap counted gpt-oss reasoning and cut
  replies before any JSON; now min(8,192, context/2), with a clear error on a cap hit.
- **Failed items of scheduled tasks notify the owner** (action notice per run with each
  item's ref, from/subject and error). Before, they were only counted while the cursor
  moved past them.
- **Scheduled tasks' runs are claimed before one-off batches** (`lane` on runs; queued
  runs backfilled at startup).
- **Runner 0.4.0: no more silent truncation or runaway replies.** The runner set neither
  `num_ctx` nor `num_predict`, so Ollama's 4,096-token default silently truncated long
  items, and a model could generate until the 600 s timeout (one call held the queue
  10+ min). It now sizes `num_ctx` per run (buckets 8K/16K, model caps), cuts oversize
  items itself with a visible marker, caps replies at 2,048 tokens, and reports `num_ctx` +
  `items_truncated` in run evidence (only when items exist, so the server's
  "0 items, no evidence" guard still fires).
- Ephemeral reporter identities (`ctx-reporter-*`) replace their earlier sessions on start
  instead of piling up (108 active sessions → 18).
- Spec names that differ only by case are refused; `get_spec` suggests the existing twin.
- Recall no longer serves other agents' session digests and logs scores per recall event.
- Mongo container `nofile` ulimit raised to 64000.
- **Background tasks no longer die when any client disconnects.** The MCP SDK enters
  the app lifespan once per client session; its teardown was cancelling the
  process-global scheduler and SSE keepalive (and resetting the Chroma client) on every
  disconnect. That is why `memory_set_reminder` delivery stalled intermittently. The
  teardown is removed; the idempotent `start_*` calls self-heal on each session.

## [1.39.0] - 2026-09-10

If you run a junto-memory server, the two `Changed` items below alter behavior on
your next restart — read the **Upgrade note** under each.

### Changed
- **Global guidelines now ship in code and seed on every server.**
  `src/shared_memory/global_guidelines.py` is the source of truth for the universal
  `scope="global"` rule set; `seed_global_guidelines()` upserts all of them (by name)
  into `db.guidelines` on every boot. Previously most global rules were DB-resident
  only, so a fresh or peer server started with almost none. Global scope is
  code-managed and **read-only through the `memory_guidelines` tool** (`set`/`delete`
  on a global rule are refused).
  - **Upgrade note:** on your next restart the seeder re-asserts these rules, so a
    live DB edit to a *global* rule is overwritten by the code version. Put fleet- or
    deployment-specific rules under `scope="<project>"` (still writable at runtime via
    `memory_guidelines`). To remove a shipped global, delete it in code **and** delete
    its `db.guidelines` row once (the seeder never deletes non-code rows).
- **`execute-don't-ask` guideline generalized.** The shipped default now states the
  recoverability principle (do reversible work; a human approves the irreversible;
  restoring never needs approval) and **defers the exact approval boundaries to a
  per-fleet "approval contract"** (a spec or project-scoped guideline) instead of
  hard-coding one fleet's staging/prod/merge policy.
  - **Upgrade note:** define your own approval boundaries — e.g.
    `memory_define_spec(name="approval-contract", ...)` or a `scope="<project>"`
    guideline — rather than relying on the shipped rule for your specific gates.
- **Docs reconciled to the "run longer sessions" context bands.** The README, the
  agent/coordinator `CLAUDE.md` templates, and the reference doc now match the
  server's `session_length_discipline` guideline (keep working <500K, watch
  500–800K, park >800K; coordinators shift ~150–200K lower) and drop the stale
  200K-era "park after 1–3 tasks" heuristic.

### Fixed
- **Envelope-leak write-time lint false-negative.** The tail-guard only fired when an
  envelope token sat *immediately* after a field's closing tag, so the two dominant
  real leak shapes slipped through at write time — `record_learning`'s
  `…</details><project>…</invoke>` and `end_session`'s `…</summary><files_modified>…`,
  plus a stray-quote variant. The guard now also recognizes the emitters' own bare
  parameter-tags **when corroborated** by a real envelope token elsewhere in the tail,
  so a doc that merely *documents* the leak shape is never truncated (no false-positive
  data loss). Also routed `end_session` (summary) and `register_function` through the
  shared recovery path. Transparent to callers; broadens write-time leak coverage.

### Added
- **Bearer / header authentication** (`design:header-auth-v0`). When `MCP_AUTH_ENABLED=true`,
  `memory_start_session` now accepts the API key from an `Authorization: Bearer <key>` HTTP
  header in addition to the explicit `api_key` tool argument. This lets adopters configure
  auth the standard MCP way — a `headers` block in `~/.mcp.json` — instead of injecting the
  key into the system prompt. Verified end-to-end against a live Claude Code client
  (CC forwards the static header untouched; the server resolves it to the keyed role).
  - Precedence: explicit `api_key` arg wins; header is the fallback; keyless stays
    `agent`-tier; a present-but-invalid header key hard-rejects (fails loud).
  - New surface: `auth.py` `parse_bearer_token()` + `_header_api_key` contextvar;
    `auth_header_middleware` ASGI wrapper in `__main__.py`; one-line fallback in
    `tools/sessions.py`.

## Earlier

This file was introduced 2026-06-04. For history before this point, see the git log and the
in-server architecture spec (`memory_get_spec(name="architecture:shared-memory-v1")`).
