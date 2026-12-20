# Changelog

All notable changes to Grid are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions use
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Lazy agents plan on the windows their subscription actually reports, not on a
  fixed pair: the planner, the situation, the chart and the capacity form all
  take the window set from the subscription (`core/lazy/windows.py`,
  `core/lazy/planner.py`, `core/lazy/situation.py`). A provider becomes a lazy
  subscription by declaring `subscription: {label, windows: {name: {label,
  hours, anchored}}}` in its config (`schemas/schemas.py`); no vendor list
  remains in the page or in the accounting (`web_chat/lazy/accounts.py`).
- The lazy page's subscription picker lists every subscription the server has,
  open or with the reason it is not (`state.subscriptions`); it appears when a
  task is created and in the settings, never as cards over the task list.
- `core/user_config.py`: the operator's own configuration lives outside the
  repository, in `~/.grid/config` (`GRID_CONFIG_DIR` moves it), mirroring the
  checkout's relative paths. A file in that layer replaces its repository
  counterpart for reading and is where every edit through the web chat is
  written back; an absent file means "use the shipped default". A stash, a
  checkout of an older commit or a revert can therefore no longer change the
  live models, providers, agents and policies - and a bad line in a commit no
  longer takes the site down on its next start. `python -m core.user_config
  list|adopt|show|reset` shows and manages the layer.
- Several keys per provider, shaped like several models per agent:
  `ProviderConfig.api_keys` names each key (`name`, `api_key_env` or `api_key`),
  requests try them in the configured order, and a key that is out of quota
  hands the request to the next one (`core/credentials.py`,
  `core/model_access.py`, `core/fallback_model.py`, `core/agent_factory.py`).
  A key whose variable is unset is left out instead of breaking the provider.
- `core/key_health.py`: a key the provider refused for quota moves to the end
  of the order until it resets, and every key stays reachable.
- Per-key OpenCode Go usage: `web_chat/opencode_quota.py` reads each key's own
  5-hour, weekly and monthly windows from `GET <base_url>/usage` (a status call
  that spends nothing), and the Usage page shows one card per key
  (`web_chat/usage_snapshot.py`). The spent key names the window that refuses
  and when it resets, and is rested until then.

### Changed

- `catalog/providers.yaml`: OpenCode carries `api_keys: main, reserve` and
  draws both from the environment (`OPENCODE_API_KEY`,
  `OPENCODE_RESERVE_API_KEY`); no key is written into a tracked file.
- Per-key cards are decided by the provider's endpoint, not by a new
  `usage.mode` value, so a config written for an older server keeps working and
  a mode this server does not know cannot fail validation.
- The configuration page draws a provider's `api_keys` as one fold per key
  (add, remove, move up/down) instead of dropping the field, so every key of a
  provider is visible and editable there.
- A single `api_key` written beside `api_keys` is one more key, tried last,
  rather than a validation error: a key pasted into the file to unblock a
  server is used instead of stopping it.
- The open execution block of an answer - its status, steps and time - is one
  rounded surface with roomier text padding, instead of a square headline over
  loose rows (`web_chat/styles/reasoning.css`).

### Fixed

- One code index is built once, however many callers ask for it at the same
  time: an auto-run's `init_codegraph`, a person's, two chats preparing the
  same space, the first question that finds no index and a `codegraph_reindex`
  share the build already running in this process, keyed by the index file
  itself rather than by the set of spaces one call names
  (`core/codeindex/shared.py`, `tools/codegraph_tools.py`,
  `core/codeindex/answers.py`). A budget that ends stops the waiting, not the
  build, so the next call reads what it wrote instead of writing the same
  index twice. A build another *process* holds is only visible as SQLite's
  write lock: it is not joined, taken over or broken, and the message says so.
  A timeout now names the space and the stage - waiting for a free worker,
  reading the sources, reading the status, or a write lock a SQLite probe saw
  held at that instant - so an auto-run's failure line and its log say where
  the time went. That probe is reported as what it saw, never as proof that
  another process is building; and a build that finishes between its submit
  and the bookkeeping that follows no longer deadlocks the caller.

- A new chat no longer opens with a copy of its project's notes pushed in, and
  a copy already stored is left out of every reader that would show it - the
  page, the title, the model's history, search, an export, a published
  snapshot, a memory, a daily report and a review's evidence - by its stored
  metadata (`type` "context_seed", `source_id` "project:…"), never by its
  words. The chat catalog is a derived index and is rebuilt once on open, so a
  row an older build wrote stops answering a search with the seed
  (`core/context.py`, `core/conversation_catalog.py`, `web_chat/digest.py`,
  `web_chat/review/evidence.py`). Two leftovers keep the text: an SDK session
  stores the seed as an ordinary user item without the metadata, so it cannot
  be told from a typed message without reading it (left as it is), and an
  export downloaded before this change is a copy the server no longer owns.

- A large upload no longer looks frozen at "0% · 0 KB/s" while it is in fact
  travelling. The bar, the speed and the time left now count the bytes
  `XMLHttpRequest.upload.onprogress` reports for the chunks still in the air, so
  they move from the first second instead of waiting for a whole chunk to land;
  the percentage is shown to a tenth (`web_chat/js/files/transfer.js`,
  `web_chat/js/files/page.js`, `web_chat/js/ui/composer.js`,
  `web_chat/js/project-share.js`).
- A chunk is abandoned only when it moves no byte for 45 s (it was 15 s, which
  a phone's uplink calls a stall while it is still working), and the wait for
  the server's answer after the last byte of a chunk gets a grace of its own, so
  a live chunk is no longer killed on the finish line. An upload opens with one
  chunk in flight and brings the others in once the first has landed - three
  chunks at once only split a mobile uplink three ways and delay the first sign
  of life. A pause for the network keeps its message ("continuing from …
  sent") until bytes actually move again.
- A chunk is 4 MiB for a new upload (`DEFAULT_CHUNK_MB`) and 8 MiB where a
  policy predates the setting (`web_chat/chunked_uploads.py`,
  `schemas/schemas.py`); a session that is already open keeps the size it was
  opened with, so a half-sent upload goes on at its old offsets
  (`web_chat/chunked_uploads.py`).

- The configuration page's revision is the revision of the document *in force*.
  It used to hash the checkout's file while showing the user layer's text, so
  once the operator had a file of their own every save was refused as
  "configuration changed since it was loaded" - the page showed one version and
  the server compared another.
- The lazy agents page scrolls its own document again. The chat shell's locked
  body (`overflow: hidden`, `height: 100%`) clipped everything below the first
  screen, so the lower task cards and their Pause/Edit buttons could not be
  reached (`web_chat/styles/lazy.css`).
- Wide tables in an answer are no longer cut off at the message column. The
  message's `content-visibility: auto` brought paint containment with it, which
  clipped the table that is deliberately centred past the column; a message
  holding a table now keeps its normal box (`web_chat/styles/chat.css`).
- A collapsed execution row keeps its left rounding: it no longer hangs 4px
  into the message's paint clip through a negative margin
  (`web_chat/styles/reasoning.css`).
- A lazy task card no longer hides the right part of itself on a phone. The
  card is a grid with one auto column, and that column took its minimum from
  the title - a single nowrap line, ~550px - so the steps, the plan line and
  the buttons were laid out at that width and `overflow: hidden` cut them off
  at the card's edge; the column is now `minmax(0, 1fr)` and those rows wrap
  (`web_chat/styles/lazy.css`).


## [0.2.0] - 2026-10-23

Revision safety foundation for stored conversations. **Prepared, not activated:**
this entry describes what the 0.2.0 code implements. No server restart, image
publication or configuration change was performed as part of preparing it; the
update is activated by the user after a backup and review
(`docs/release-process.md`).

### Added

- `core/revisions.py`: immutable, content-addressed revision manifest per
  conversation, pinned on the first turn that writes into it and stored with the
  conversation. A manifest carries the Grid version, runtime (Python minor
  series, implementation, OS), four independently versioned contracts and a
  secret-free projection of the resolved system configuration.
- Four separate contracts, so their compatibility questions stay distinct:
  `history` (serialized history fields), `checkpoint` (a workspace-before-turn
  snapshot that resumes workspace files only), `runtime` (JSON serialization)
  and `tools` (stored tool-call semantics; permissions stay with the action
  policy).
- Fail-closed compatibility gate before routing, warm-up and any external
  operation, shared by web chat, lazy agents and the CLI (`core/factory/turns.py`).
  Unknown conversations and context managers without a revision API are refused;
  `revision_trusted_ephemeral = True` is the only explicit opt-out for callers
  that keep no conversations.
- Machine-readable refusal reasons (`revision.*` codes) on
  `ContextCompatibilityError`, carrying the context id and what differed, with
  no secrets in the message or details.
- Package-relative external material in the system digest: instruction files of
  system skills and source trees of local tool packages (`tool_package`,
  `project_tools`). Editing such a file refuses continuation just like editing
  `config.yaml`.
- `tools/release_check.py`: offline, side-effect-free validator that compares
  `releases/manifest.json` with `core/revisions.py` and `core.__version__`, with
  a human summary and `--json` output.
- `releases/manifest.json`: machine-readable release record (`schema_version` 1),
  currently `prepared`, describing 0.2.0 and its contracts.
- `docs/revisions.md` (what is pinned, compatibility, refusals, legacy, privacy,
  limits) and `docs/release-process.md` (publication criteria, safe update and
  rollback).
- `core/migration.py`: **reference-only bootstrap** (`action =
  "context.reference_bootstrap"`, `version = 1`) as the one supported way
  forward for a conversation that cannot continue here - legacy (no manifest)
  or pinned to another Grid version, runtime or resolved system. It creates a
  **new empty** conversation pinned to this environment and records an explicit,
  machine-readable reference to the old one; nothing is adopted, replayed or
  executed. The source is never written, re-pinned, edited or deleted and keeps
  its own state byte for byte; the record states its provenance honestly -
  `unknown` for a legacy conversation, the pinned revision (version and digest)
  for an intact but incompatible one. Messages, executions, agent SDK sessions,
  queued messages, a pending run, checkpoints, workspace files, approvals,
  credentials and the action policy are **not** imported: they are named with
  counts only, and history is referenced by digest, never loaded as executable
  state. Dry run first (writes nothing, returns a token bound to the exact source
  content, manifest and metadata); applying needs that token **and**
  `confirm=true`, recomputes the plan under a process lock, and refuses a changed
  source as `migration.confirmation_stale`. The target's pin and record are
  stored strictly before success, so a failed pin leaves no half-migrated
  conversation; a repeated apply in the same environment returns
  `migration.completed` for the same target (idempotent). A target whose
  configuration no longer resolves is `migration.target_incompatible`: it is
  never re-pinned, and the safe next step is to bootstrap from that target.
  Future-format, malformed, tampered and unknown-integrity records are refused
  fail-closed.
- Web chat API: `GET /api/chat/conversations/{id}/migration` (dry run) and
  `POST /api/chat/conversations/{id}/migration` with
  `{"plan_token": "...", "confirm": true}` (`MigrationRequest`), owner-scoped
  and holding the conversation's turn slot while it runs.
- Web chat UI: the rail's "Reference-only copy…" action runs the preview and
  states what is never imported or restored before the owner ticks consent and
  sends the bound token; the new empty chat carries a persistent banner with a
  link to the source, so an old thread can be read and copied by hand - it is
  not handed to the agent automatically. `web_chat/space.py` never prunes an
  empty conversation that is a bootstrap target.
- CI: a `release` job runs the offline validator before installing
  dependencies, checks that the checkout holds no `.env`, and runs the focused
  revision tests. CD additionally requires the release tag to match the
  manifest's `current` version.

### Changed

- `core/__init__.py`: version `0.1.0` -> `0.2.0`.
- `core/context.py`: conversations persist and load their revision manifest in
  both the JSON file and the encrypted conversation store; pinning is immutable
  (an existing manifest is never replaced, a legacy conversation is never
  adopted); branching a conversation copies its manifest under the new context
  id.
- **Exact, conservative equality** for continuation: Grid version, supported
  manifest and contract versions, exact contract digests, Python minor series
  and exact resolved-configuration digest. Any difference refuses; a matching
  secret-free projection does not make a conversation compatible.
- Permissions remain authoritative in the action policy for every turn, pinned
  or not. A manifest never grants or widens access.
- Secrets never enter a manifest: prompts, credentials, environment values and
  absolute paths are not stored. Only a projection (agent/model/tool keys,
  providers, context sizes, resolved limits, policy mode and file name) is kept;
  digest material is redacted, credential-looking files are never read, and
  source files are hashed in full (sha256) - there is no size-only
  fingerprinting. Rotating a credential does not invalidate a conversation;
  changing a prompt does.

### Not included

- **No migration of history.** A conversation stored before revisions (no
  manifest) is legacy: readable, never continued, never adopted or re-pinned.
  There is no conversion that makes old history continuable, and no messages,
  executions, sessions, checkpoints, queues, approvals, credentials or workspace
  files move into another conversation. The only supported path is a
  **reference-only bootstrap**: a new empty conversation plus a reference to the
  old one.
  - **No automatic availability of old content.** The reference is a link for a
    person, not context for the agent, the model or the tools. Pasted text
    becomes part of a new request; it is not executable state.
  - **No permission change.** The new conversation runs with the ordinary
    current permissions of its configuration and action policy; the reference
    record and its confirmation grant nothing.
- **No in-place re-pin.** Editing or copying a manifest does not make a
  conversation continuable; a changed manifest fails as tampered and one from
  another conversation fails as a context mismatch.
- **No replay and no exactly-once.** The manifest describes compatibility of a
  stored conversation only. It does not replay a turn, restore Python process
  state or an in-flight request, and it does not make external operations happen
  exactly once.
- No automatic activation, image publication or restart in this revision.

### Notes

- Conversations pinned by another Grid version, another Python minor series or
  another resolved system configuration are refused with a `revision.*` code;
  restoring the previous configuration and restarting makes them compatible
  again.
- A resumed or branched conversation is judged by the stored manifest, never by
  a manifest held only in memory.
- `tests/test_revision_compatibility.py` covers pinning, refusal codes,
  tampering, legacy read-only behaviour, secret-free storage, the gate position
  and the release manifest validator.
- `tests/test_context_migration.py` covers the migration dry run and its
  no-write behaviour, token binding, confirmation and staleness, one empty pinned
  target with the original preserved, the excluded
  approvals/queues/sessions/credentials state, idempotence, tampered, future,
  malformed and foreign sources, `target_incompatible` without re-pinning, and
  the owner-scoped API. `tests/web_chat_reference.test.mjs` covers the UI path.

## [0.1.0] - baseline

Baseline release before revision pinning existed. Conversations stored by 0.1.0
carry no manifest; under 0.2.0 and later they are legacy: readable, not
continuable, never re-pinned.
