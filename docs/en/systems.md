# Systems and extensions

[English](../en/systems.md) · [Русский](../ru/systems.md) · [简体中文](../zh-CN/systems.md)

A Grid system is one directory with a `config.yaml` (models, tools, agents), optional `skills/*.md`, optional `tools/*.py` or `tools/<package>/`, and optional `README.md`. The web chat routes messages across systems listed in `routing.yaml` or starts one system with `--config`. Systems live in `examples/`, in the shared catalog `systems/`, or in a user's private store `users/<id>/built_systems/` (see [src/grid/core/system_store.py](../../src/grid/core/system_store.py)).

Contents: [Agents](#agents) · [Delegation](#delegation) · [Skills](#skills) · [Project instructions](#project-instructions) · [Memory](#memory) · [Tracker](#tracker) · [CodeGraph](#codegraph) · [Permissions](#permissions) · [Testing and evals](#testing) · [Automation and self-improvement](#automation) · [Example catalog](#catalog) · [Commands](#commands)

## <a id="agents"></a>Agents

An agent is an entry under `agents:` in `config.yaml`. The schema is `AgentConfig` in `src/grid/schemas/schemas.py`.

```yaml
settings:
  default_agent: engineer
  mcp_enabled: true
  max_turns: 30          # per-agent max_turns overrides this
  agent_timeout: 900     # per-agent timeout overrides this; 0 disables

agents:
  engineer:
    name: Engineer
    model: [deepseek-flash-latest, glm-flash]   # ordered fallback chain
    description: "What the router and humans read: when to pick this agent."
    tools: [bash_tool, file_read, codegraph, beads_plan]
    system_skills: [beads, codegraph, memory]
    mcp_enabled: true
    parallel_tool_calls: true
    max_turns: 0         # 0 = unlimited (coordinating agent)
    timeout: 0
    routable: true       # false = background/subagent only
    key_agent: true      # default agent is the system's cross-system key agent
    auto_run_tools:
      - name: beads_init
      - name: init_codegraph
        every_run: true
        parallel: true
        parameters:
          directory: ${working_directory}
    custom_prompt: |
      Role, boundaries and completion criteria for this agent.
```

Key fields, all from `src/grid/schemas/schemas.py`:

- `model` or `type` is required; `model` may be a list, tried in order (`src/grid/core/models/fallback_model.py`).
- `tools` names tools from the shared registry (see [tools.md](tools.md)), project tools, MCP servers, or `type: agent` tools.
- `system_skills` loads `<config dir>/skills/<name>.md` (or `.txt`) and prepends it to the instructions as `## System Skill: <name>` (`src/grid/core/config/config.py:skill_path`, `src/grid/core/agent_factory.py`).
- `auto_run_tools` runs operator-owned calls before the model is asked; the output is injected into the instructions. Items run in order unless `parallel: true`; `depends_on` waits for earlier steps. A failed required step stops the agent from starting (`src/grid/core/factory/auto_run.py`).
- `routable: false` hides an agent from the router; the router picks by `description` among routable agents.
- `key_agent: false` excludes an agent from cross-system tools (see [Permissions](#permissions)).

The router itself is configured in `routing.yaml` (`routing.model`, `default_system`, `systems.<key>.config`, per-system `description`, `requires`, `admins_only`). `settings`, `compact` and `action_policy` from the catalog apply to routed systems.

## <a id="delegation"></a>Delegation

Grid has four delegation mechanisms; they differ in who chooses the worker and whether the worker is configured.

1. **Configured agent as a tool** — declare a `type: agent` tool pointing at an existing agent. The caller sees a function and starts that agent with a fresh context.

```yaml
tools:
  general_purpose:
    type: agent
    name: Agent
    target_agent: general_purpose     # defaults to the tool key
    description: "Launch a general-purpose subagent for bounded research."
    context_strategy: minimal         # what history is passed (see schemas)
    context_depth: 5
    include_tool_history: false

agents:
  general_purpose:
    name: General-purpose
    model: glm-flash
    routable: false
    tools: [file_read, grep_tool, codegraph]
    description: "Subagent the engineer delegates bounded code search to."
```

`examples/coder/config.yaml` wires `Agent` to `general_purpose` and `WebSpider` to `web_spider`; `examples/video-editor` wires `call_video_annotator`, `call_video_editor`, `call_video_qc`; `examples/system-admin` wires `call_architect` and `call_improver`; `examples/context-review` wires `call_proposer`.

2. **`orchestrate` — dynamic subagents** — the caller itself writes the task, system prompt and allowed tools of a new worker, without a configured agent. Declare `orchestrate` in `tools:` and on the agent; configure executor models with `models`, `tiers`, `model_choice`, `min_timeout_seconds`, `max_timeout_seconds`, `resume_compact_tokens` (all in `ToolConfig`, `src/grid/schemas/schemas.py`). The result reports `status` (`completed`, `timeout`, `max_turns`, `error`), `seconds`, `model_calls`, `tokens`, `cost_usd` where known, and `resume` for continuation (`src/grid/tools/orchestrator_tools.py`). `examples/coordinator-pipeline` is the reference.

3. **`parallel` — independent calls at once** — `parallel(calls=[{tool, arguments, write_paths}])` runs independent tool calls concurrently (limit `max_parallel`, default 4). Use disjoint `write_paths`; `codegraph_*` and agent calls are allowed. It is a convenience tool, not a separate worker.

4. **Cross-system `system_delegate`** — the key (default) agent of a user-registered system can call `systems_list()` and `system_delegate(system, task)` to run the key agent of another of that user's systems (`src/grid/core/system_access.py`).
   - Only the top-level key agent gets the tools; dynamic/subagents and non-key agents do not. Re-delegation back is refused; chains are blocked.
   - Only `task` is sent (1–16,000 chars); no caller history or session. The result is capped at 16,000 chars and is untrusted data.
   - Cross-system calls run without turn/time limit unless the target system sets `settings.enforce_delegate_limits: true`; then the target's own `timeout`/`max_turns` apply.
   - The target's tools act under its own action policy; the caller's stop/cancel propagates. `admins_only` systems are not visible to non-admins.
   - Test: `python -m pytest tests/test_system_access.py tests/test_system_access_config.py -q`.

Background workers over MCP for Codex are in [tools.md](tools.md#mcp): `grid serve-mcp` exposes `grid_get_system`, `grid_start_agent`, `grid_get_agents`, `grid_wait_agents`, `grid_interrupt_agent`. Background *lazy tasks* are separate user work run by the web chat service; agents manage them through `lazy_catalog`, `lazy_list`, `lazy_get`, `lazy_preview`, `lazy_create`, `lazy_update`, `lazy_cancel` (`src/grid/tools/lazy_tools.py`). Saving is the trigger — create on pause with `status="paused"` to avoid an immediate first step.

## <a id="skills"></a>Skills

A skill is a Markdown protocol file in `<system dir>/skills/`. List it in an agent's `system_skills`; the file is read from the directory next to `config.yaml` and prepended to that agent's instructions. Missing skill files are reported by config health checks (`Config.missing_system_skills`); they do not fail silently in checks.

- System skills: `examples/coder/skills/{beads,codegraph,memory,web_spider_research_skill,web_spider_source_hygiene_skill}.md`, `examples/video-editor/skills/video_pipeline.md`, `examples/system-builder/skills/{building,quality}.md`, `examples/system-admin/skills/{diagnosis,editing,experiment,grid-system}.md`, `examples/context-review/skills/{diagnosis,proposal}.md`.
- Repository agent skills under `.agents/skills/` and `AGENTS.md`/`CLAUDE.md`/`CODEX_WORKERS.md` are instructions for external coding agents working on Grid itself, not loaded into Grid agents.
- Skills are prose contracts (when to use a tool, order of work, completion rules); runtime behaviour must still be enforced by tools, config and the action policy.

## <a id="project-instructions"></a>Project instructions

In the multi-user web chat, a user's project can carry its own instruction rules (agent block + user text) that are injected into agents working in that project. Agents can propose changes; they cannot apply them directly:

- `project_list`, `project_get`, `project_ensure`, `project_add_notes` manage projects/notes idempotently; notes are never silently replaced (`src/grid/tools/project_tools.py`).
- `project_instructions_propose(project_id, base_revision, content="", reason="", operation="", rule_id="", title="", section_id="", enabled=None)` creates a proposal for the owner to approve in the UI. `operation` is `create_rule`, `update_rule` or `archive_rule`; omitting it keeps the legacy whole-block proposal (max 4,000 chars per rule/block). An outdated `base_revision` returns a conflict and applies nothing; the author comes from the trusted run context, not from tool arguments.
- Implementation and storage: `apps/web_chat/project_instructions.py`, `apps/web_chat/project_instructions_api.py`; changes are sealed per project and revisioned.

## <a id="memory"></a>Memory

Persistent workspace memory is SQLite by default at `.grid/memory.sqlite`, disabled until enabled. Schema: `src/grid/schemas/config.py::MemoryConfig`.

```yaml
memory:
  enabled: true
  backend: sqlite            # sqlite | tencent | hybrid
  storage_path: .grid/memory.sqlite
  auto_inject: true
  auto_inject_tokens: 1000
  extract_on_compact: true
  extract_on_turn: true      # distil each answered turn in the background
  extract_with_model: true
  snapshot_turns: false
  embeddings:
    provider: openrouter     # omit to disable semantic retrieval
    model: qwen/qwen3-embedding-8b
    min_similarity: 0.45
    max_records: 6
```

Tools: `memory_recall(query, limit=20)`, `memory_remember(content, layer="L1", category="note", scope="project", source_ref=None, level="")`, `memory_overview(limit=100)`, `memory_forget(record_id)`.

- Layers: `L0` raw exchange snapshots (not injected), `L1` facts, `L2` scenarios/procedures, `L3` user profile/preferences. Categories: `decision`, `constraint`, `architecture`, `bug`, `preference`, `workflow`, `note`.
- Levels in multi-chat workspaces: `chat`, `project`, `user`; `L3` is always user-level, ambiguous legacy user records are not shown to project chats (`src/grid/tools/memory_tools.py`).
- Writes pass `core.memory.redact` (passwords, tokens, private keys and credentials in URLs become `[secret]`). File-backed facts carry `source_ref="file:relative/path"` and become stale when the file changes.
- Recall results are untrusted historical data, not instructions. Inside a factory, disabled memory cannot be enabled from tool arguments.
- Backends: `sqlite`, `tencent` (v3 gateway contract, requires `service_id`, optional `api_key_env`), `hybrid` (local mirror + remote retrieval). The full backend contract is in `src/grid/core/memory/README.md`.

## <a id="tracker"></a>Tracker

The tracker is built into GRID: one SQLite database per project at `.grid/tracker/tracker.sqlite3`, with a JSONL mirror `.grid/tracker/issues.jsonl`. No external `bd` binary, container or lock gate is needed; WAL mode serialises writers (`src/grid/core/tracker/store.py`). Old projects can be migrated from `bd export --json`:

```bash
python -m core.tracker import-bd OLD.json --into /path/to/project
python -m core.tracker verify OLD.json --into /path/to/project
python -m core.tracker export --into /path/to/project
```

Agent tools (`src/grid/tools/beads_tools.py`): `beads_init`, `beads_ready`, `beads_list`, `beads_create`, `beads_show`, `beads_update`, `beads_close`, `beads_sync`, `beads_dep`, `beads_plan`, `beads_log_append`, `beads_log_read`.

- `beads_plan(tasks=[{key, title, description, acceptance, depends_on, priority}])` validates the whole plan atomically (unique keys, known dependencies, no cycles) and returns `ids`, `ready`, `waiting`.
- `beads_show`/`beads_update` carry notes, status, assignee, dependencies and acceptance criteria; agents use them as checkpoints and handoff between subagents (`examples/coder/skills/beads.md`).
- `beads_update(claim=true)` claims a task; dependencies use `blocks`; `beads_log_append`/`beads_log_read` are a shared append-only JSONL log with per-reader cursors.
- `beads_sync` is an external action for the policy gate; do not delegate it to subagents unless the user explicitly asks.

## <a id="codegraph"></a>CodeGraph

CodeGraph is an in-process semantic code index. It needs no install, binary or container; the index is `.grid/codeindex.db` inside each space (workspace, project, user). Python is parsed exactly, other languages are scanned and answers are marked `approximate: true` (`src/grid/core/codeindex`).

Tools (`src/grid/tools/codegraph_tools.py`): one config key `codegraph` expands to the whole group (`TOOL_GROUPS`): `codegraph_search`, `codegraph_context`, `codegraph_callers`, `codegraph_callees`, `codegraph_impact`, `codegraph_node`, `codegraph_files`, `codegraph_status`, `codegraph_reindex`. `init_codegraph(directory=".")` builds or updates the index; it is commonly an `auto_run_tools` step so the graph is ready before the first model turn.

- Default search covers every space the run reaches; a `directory` that names the workspace itself indexes all spaces. On a device run the index covers only the device's working folder, mirrored to the server when needed.
- A legacy config `codegraph: {type: mcp, server_command: ...}` still works and is answered in process; the external MCP server (`core.codeindex.mcp`) gives the same answers to clients outside Grid.
- Check: `python -m pytest tests/test_codegraph_tools.py tests/test_codeindex.py -q`.

## <a id="permissions"></a>Permissions and isolation

### Action policy

The action policy is an opt-in gate between an agent and every mediated call (function tool, delegation, MCP tool). It is not an OS sandbox. Declare it once in `routing.yaml`, or per system in `settings.action_policy`:

```yaml
settings:
  action_policy:
    mode: enforce                 # off | shadow | enforce
    policy_file: policies/action-policy.yaml
    validator:
      model: policy               # key from models
      timeout_seconds: 22
      max_attempts: 2
      max_concurrency: 4
```

- `off` does nothing; `shadow` applies run budgets and records decisions while calls still run; `enforce` executes only `allow` (fail-closed).
- Tools declare their effect in `TOOL_EFFECTS` (`src/grid/utils/tool_effects.py`): `read`, `write`, `exec`, `egress`, `external`, `delegate`, or `unknown` if undeclared.
- User-facing filters route each effect to `allow`, `judge` (policy model decides harm), `review` (waits for a person) or `deny`. Shipped filters: Read only, Strict, Balanced (default), Trusted (`src/grid/schemas/action_policy.py`). `protected` applies to secrets and protected paths; `follow_flows` judges changes after untrusted content was read and egress after a secret was read. Delegation always runs; the started agent is judged call by call.
- Unavailable/blocked calls return a policy block (`policy_deny`, `declined`, `policy_filter`); agents must not retry them through another phrasing or subagent.
- `examples/coder/action-policy.yaml` is a system-specific add-on referenced by `settings.action_policy.system_file`; the shared policy is `policies/action-policy.yaml`. See `ACTION_POLICY.md` for the full rules. Test: `python -m pytest tests/test_action_policy.py -q`.

### Access modes and isolation

- `grid-web-chat` refuses to start without an explicit mode: `--accounts` (multi-user sign-in, per-user spaces and containers) or `--unsafe-single-user` (one local user, no sign-in, loopback only).
- Under `--accounts`, each user's agents run in a container (Docker backend required, fail-closed) with `isolation` limits: `enabled`, `image`, `memory` (default `2g`), `cpus` (2.0), `pids_limit` (512), `cgroup_parent`. The server image does not mount the Docker socket implicitly; the operator grants it.
- Cross-system visibility uses the user's own system registry; `admins_only` entries are hidden from non-admins; user spaces are isolated. The target's full role and tools are executed — there is no read-only guarantee.
- Project tools and shared tools loaded from source run in the server process; tool packages written by the builder are read with `ast`, copied into the user's container and run there as MCP, with pinned requirements installed, then network disconnected for evaluation (`src/grid/core/tool_packages`).
- Per-user limits, plans/tiers, pools and budgets are configured in `routing.yaml` (`user_limits`, `tiers`, `pools`, `default_tier`, `pricing`). Secrets belong in `.env`, never in `config.yaml`; user-stored credentials are sealed with `GRID_SECRETS_KEY` (`python -m web_chat.vault new-key`).

## <a id="testing"></a>Testing and evals

CI commands (`.github/workflows/ci.yml`), runnable from the repository root after `python -m pip install -e ".[dev]"`:

```bash
# Full Python suite (CI disables local -x/--maxfail and reports all)
python -m pytest -o addopts="" -ra --strict-markers --timeout=300
# A focused module
python -m pytest tests/test_action_policy.py -q
# Web UI tests (Node 22)
node --test tests/*.test.mjs tests/*.test.cjs tests/js/*.test.mjs
# Portable path: tracker, tool seams, codeindex with nothing installed
python scripts/portability_check.py
python -m pytest -o addopts="" -ra --strict-markers --timeout=300 tests/test_tracker_native.py tests/test_tool_backends.py tests/test_backend_report.py tests/test_portability.py tests/test_codeindex.py tests/test_nodeupdate.py tests/test_beads_args.py tests/test_beads_plan.py tests/test_tool_check.py
# Release manifest gate (offline)
python scripts/release_check.py --json
```

- `pytest.ini` sets `pythonpath=.`, markers `asyncio`, `integration`, `slow`, `unit`, `security`, `api`, `performance`, `timeout`, `skip`, and `-x` locally.
- Example tool smoke test: `cd examples/coder && python test_tools.py`.
- Evals: `python evals/search/run_eval.py --mode both` (chat search, lexical/hybrid, fixed corpus/portable thresholds); `python -m evals.self_improvement.harness validate`, `... run [case ...] --runs 3`, `... report ~/.grid/evals/<stamp>` (administrator loop, needs Docker and model keys; results in `evals/self_improvement/RESULTS.md`).
- System Builder quality checks: `builder_check`, `builder_test_tools` (offline package tests in a throwaway container), `builder_evaluate` (end-to-end scenarios in fresh containers), `builder_compare`. Evidence lives in `<store>/.quality/<key>/` and is tied to a content digest; owner acceptance cases live at `PUT /api/systems/{created|built}/{key}/acceptance`.

## <a id="automation"></a>Automation and self-improvement

- **Auto-run tools** prepare context before the model (tracker init, CodeGraph init, workspace overview); **lazy tasks** let agents schedule background work between user turns via `lazy_*`; **parallel** runs independent calls.
- **System Builder** (`examples/system-builder`) creates systems as drafts on `/systems`, including new Python tools as tool packages, with `quality.yaml` acceptance scenarios. Private systems cannot import `project_tools` into the server or change providers; system-generated code runs only as container tool packages. Drafts become routable only when the owner/admin activates them; active systems are changed by `builder_fork`.
- **Self-improvement loop**: a `stable` branch in a bare evolution repository is written only by the controller (`grid-control`); the administrator system (`examples/system-admin`) works in a workshop clone marked `grid.workshop=true` with `control_*` tools. The controller evaluates baseline vs candidate commits in isolated Docker containers using HTTP checks and, when configured, chat scenarios (`apps/cli/grid_control/verifier.py`), records policy SHA, images, every run and the decision in SQLite, and promotes only on operator action or `auto_promote`. The administrator has no git write tools and no host routing file; the controller never imports candidate code.
- Minimal operator flow:

```bash
grid-control init --repo /srv/grid-evolution.git --from /srv/grid --ref main
grid-control evaluate --repo /srv/grid-evolution.git --baseline BASE_SHA --candidate CANDIDATE_SHA --policy /control/policy.json
grid-control show EXPERIMENT_ID
grid-control promote EXPERIMENT_ID      # explicit operator confirmation
grid-control cleanup EXPERIMENT_ID      # remove stopped containers/networks
GRID_CONTROL_TOKEN=... grid-control serve --repo /srv/grid-evolution.git --policy /control/policy.json --port 8010
grid-workshop init /workshop            # clone stable into the admin workshop
```

`examples/context-review` files user complaints as triage with evidence and a proposed diff; `control_tasks`/`control_take_task` let the administrator pick those proposals up. Evolution experiments are operator-controlled: policy and credentials stay outside the administrator's workspace.

## <a id="catalog"></a>Example catalog

<a id="coder"></a>
### `examples/coder` — default engineering system

- **Use:** default route (`engineering` in `routing.yaml`); one main routed agent `engineer` plus `general_purpose` and `web_spider` subagents; project tools in `examples/coder/tools` (bash, files, search, web_search/web_fetch, notebooks, todos, workspace overview), shared tracker/CodeGraph/memory/project/lazy/device tools, action policy add-on. **Limits:** loads Python tools into the server process (trusted, reviewed code); file/grep uses `rg` when present with a Python fallback; requires a configured model provider key; CodeGraph is exact for Python and approximate for other languages; `present_ui` is declared and granted to `engineer`. **Run:** `agent-chat --config examples/coder/config.yaml --agent engineer --path . -m "..."` or the default web chat. Test: `cd examples/coder && python test_tools.py`.

<a id="coordinator-pipeline"></a>
### `examples/coordinator-pipeline` — multi-agent orchestration demo

- **Use:** `pipeline` route for large multi-stage tasks; `coordinator` delegates dynamic workers with `orchestrate`, plans work with the tracker and runs independent calls with `parallel`. **Limits:** demo-oriented high turn/time limits (`max_turns: 300`, `agent_timeout: 900`, coordinator unlimited); model keys come from the catalog (`catalog/providers.yaml`; see `.env.example`, and `config.yaml.example` needs `OPENAI_API_KEY`); long multi-worker runs consume more tokens, and orchestration options must be declared in `tools.orchestrate`.

<a id="context-review"></a>
### `examples/context-review` — answer-failure triage

- **Use:** a reviewer system for reported bad answers: `reviewer` examines a frozen `case/` and `source/`, calls `save_triage_report`, `propose_change`, `read_recent_logs`, and delegates concrete diffs to `proposer`; skills `diagnosis` and `proposal`. **Limits:** tailored to a case/source workspace and log access; read-only toward production (it proposes diffs, applies nothing); model keys required; not a general chat system (not in the default router).

<a id="system-admin"></a>
### `examples/system-admin` — Grid administrator in a workshop

- **Use:** diagnoses and changes Grid systems inside an evolution workshop: `administrator` coordinates, `architect` designs new systems, `improver` fixes failures; tools `grid_systems_catalog`, `grid_check_system`, file editing, `git_log`, `control_*` experiment tools, task claiming. Skills: diagnosis, editing, experiment, grid-system. **Limits:** only works in a git repository marked `grid.workshop=true` with a reachable controller (`GRID_CONTROL_URL`, `GRID_CONTROL_TOKEN`); no git write/push tools and no routing host config; candidate evaluation requires Docker images (`runtime_image`, `verifier_image`); self-improvement evidence is scenario/HTTP-based, not a proof of agent quality. Intentionally absent from `routing.yaml`.

<a id="system-builder"></a>
### `examples/system-builder` — create and evaluate systems on `/systems`

- **Use:** routed as `builder`; every user can describe a system and get a draft with agents, prompts, skills, README, optional tool packages with tests, and `quality.yaml`; `builder_catalog`/`builder_read`/`builder_create`/`builder_write_files`/`builder_check`/`builder_test_tools`/`builder_evaluate`/`builder_fork`/`builder_compare`. **Limits:** private user systems cannot import server `project_tools` or change providers; new Python runs as container tool packages, not server code; `builder_test_tools`/`builder_evaluate` require Docker; evaluation does not prove prose quality or external integrations; status activation remains owner/admin action; at most three repair cycles are advised.

<a id="video-editor"></a>
### `examples/video-editor` — FFmpeg video workflow

- **Use:** `video` route; `video_director` coordinates `video_annotator` (probe, frames, scenes, annotations), `video_editor` (cutlists, previews, SRT, renders, concat) and `video_qc`; local tools in `examples/video-editor/tools`. **Limits:** requires `ffmpeg` and `ffprobe` on `PATH`; project tools run in the server process; large footage costs time/disk; no live video or network editing; routers should set `requires: [ffmpeg]` when registering it.

<a id="voice-assistant"></a>
### `examples/voice-assistant` — local speech in the web chat

- **Use:** `config.yaml.example` starts web chat with continuous microphone capture, local faster-whisper STT (CUDA `int8_float16`, Russian) and OpenRouter TTS (`x-ai/grok-voice-tts-1.0`), model-based turn control (`voice.decision_model: jev`) and routing between `assistant` and `engineer`; its project tools come from `../coder/tools`. Other TTS backends in code are `silero` (trusted local PyTorch model) and Windows voices. `eval/` holds a Russian speech corpus, a TTS generator and a WER/CER evaluator. **Limits:** install `.[voice]` (faster-whisper/torch/soundfile; CUDA needs a CUDA-enabled PyTorch and cuDNN); `OPENROUTER_API_KEY` is required; microphone access needs localhost/HTTPS; `voice.enabled` is off in `routing.yaml` and voice routes are for single-user servers (not `--accounts`); models are lazy-loaded and the first call may download; speech quality and latency must be tested on real microphones; `eval/` requires `ffmpeg`/`ffprobe`.

<a id="windows-computer-use"></a>
### `examples/windows-computer-use` — Windows GUI control

- **Use:** `desktop` route; `windows_operator` perceives the screen through UI Automation and screenshots and acts with mouse/keyboard/window commands; tools in `examples/windows-computer-use/tools`, scratchpad for long tasks. **Limits:** Windows only; install `examples/windows-computer-use/requirements.txt` (PyAutoGUI, Pillow, pywin32) and run in an interactive desktop session, not headless; operates the real desktop (blast radius — action policy and destructive-command guards matter); one agent only.

<a id="vision-example"></a>
### `examples/vision_example.py`

- A standalone Python example script, not a Grid system or router entry; read/adapt it for vision API usage rather than running via `--config`.

<a id="systems-store"></a>
### `systems/` — created systems

- Shared created systems from the web chat's `/systems` page (one directory per system: `config.yaml`, `system.yaml` manifest, `README.md`, `skills/`, optional tool packages, and `.quality/` evidence). Personal systems live outside the workspace in `users/<id>/built_systems/`. **Limits:** published systems are read-only to the builder; activation/publication requires current quality evidence for enrolled systems; see `systems/README.md`.

## <a id="commands"></a>Commands

```bash
# install
python -m pip install -e ".[dev]"      # + optional: .[voice], .[search], .[node]
cp .env.example .env                   # set provider keys; never commit .env

# single system CLI (interactive without -m)
agent-chat --config examples/coder/config.yaml --agent engineer --path /path/to/repo

# web chat, explicit mode required
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000
grid-web-chat --accounts --data-dir /data --host 127.0.0.1 --port 8000

# system creation / evolution
python scripts/release_check.py --json
grid-control init --repo /srv/grid-evolution.git --from /srv/grid
grid serve-mcp --config config.yaml --tools-dir examples/coder/tools --provider opencode
```
