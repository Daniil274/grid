# Tools

[English](../en/tools.md) · [Русский](../ru/tools.md) · [简体中文](../zh-CN/tools.md)

Tools are what agents call. Grid loads Python function tools (shared, project, or package), MCP servers, and other configured agents exposed as tools. Every call is checked by the action policy when it is enabled; a tool declares what it does rather than being guessed by name (`src/grid/utils/tool_effects.py`).

Contents: [Declaring tools](#declaration) · [Shared registry](#registry) · [Project tools](#project-tools) · [Tool packages](#tool-packages) · [Shared tool catalog](#catalog) · [MCP](#mcp) · [Agent tools and orchestration](#agent-tools) · [Effects and policy](#policy) · [Testing tools](#testing)

## <a id="declaration"></a>Declaring tools in `config.yaml`

Every tool an agent may call must be declared under `tools:`; the agent's `tools:` list names keys from that section. `ToolConfig` in `src/grid/schemas/schemas.py`:

```yaml
tools:
  # 1. shared function tool (registry in src/grid/tools/*_tools.py)
  file_read:
    type: function
    description: "Read a workspace file"
  codegraph:                    # TOOL_GROUPS expands to all codegraph_* tools
    type: function

  # 2. project tool (loaded from settings.project_tools.tools_directory)
  bash_tool:
    type: function

  # 3. tool-package function (runs in the user's container)
  word_count:
    type: function
    name: word_count
    tool_package: tools/words

  # 4. whole tool package as one MCP server
  words:
    type: mcp
    tool_package: tools/words
    description: "Count and compare words in workspace files"

  # 5. external MCP server over stdio
  terminal:
    type: mcp
    server_command: ["npx", "@modelcontextprotocol/server-filesystem", "/workspace"]
    env_vars:
      MCP_LOG_LEVEL: "info"
    add_working_directory: true
    prompt_addition: "Use this server for filesystem access."

  # 6. another configured agent as a tool
  call_reviewer:
    type: agent
    name: call_reviewer
    target_agent: reviewer
    description: "Ask the reviewer agent to examine a finding."
    context_strategy: minimal
    include_tool_history: false

  # 7. orchestration / parallel primitives (see below)
  orchestrate:
    type: function
  parallel:
    type: function
    max_parallel: 4
```

Useful global settings: `settings.mcp_enabled` (master switch for MCP tools), `settings.max_tool_output_tokens` / `max_tool_output`, `settings.tools_common_rules` (text appended to tool guidance), `settings.project_tools` (below).

## <a id="registry"></a>Shared tool registry

`src/grid/tools/function_tools.py` auto-discovers every `src/grid/tools/*_tools.py` module and loads its `FOO_TOOLS` dict (`FOO` = module name in upper case). `file_tools` and `git_tools` are loaded eagerly; later modules lazily. A module declares:

- `*_TOOLS` — `{name: FunctionTool}` exposed to configs;
- `TOOL_GROUPS` — optional group key expanding to a list of tool names (e.g. `{"codegraph": [...]}`);
- `TOOL_EFFECTS` — what each tool does for the action policy (`read`, `write`, `exec`, `egress`, `external`, `delegate`; optional path/command argument names);
- `TOOL_ISOLATION` — where it runs (`workspace`, `container`, `systems` from `utils.tool_isolation`);
- `TOOL_REQUIREMENTS` — external programs/backends for health checks (`utils.tool_requirements.Requires`);
- `TOOL_EXECUTES_ON_DEVICE` — tools that run on the chat's device instead of the server;
- `TOOL_BACKENDS` — executor/backend report for health.

To add a shared tool: create `src/grid/tools/<name>_tools.py`, decorate functions with `@function_tool` from `agents`, export `NAME_TOOLS`, and declare effects/isolation. Verify `python -m pytest tests/test_tool_check.py tests/test_tool_backends.py -q`.

## <a id="project-tools"></a>Project tools

Project tools are Python modules in a system's own directory (typically `./tools`), imported into the server process when the system loads. Enable them in `config.yaml`:

```yaml
settings:
  project_tools:
    enabled: true
    tools_directory: "./tools"
    base_tools: []          # optional extra shared tool names
```

The loader scans `*.py` in `tools_directory` (skipping names starting with `_`), imports each module, and registers functions that are `agents` `FunctionTool` objects, wrapped functions, or callables defined in that module. It also collects `TOOL_REQUIREMENTS`, `TOOL_ISOLATION`, `TOOL_EFFECTS` and `TOOL_EXECUTES_ON_DEVICE`. Modules that shadow a top-level package import under a unique internal name, so several systems can be loaded in one process (`src/grid/core/managers/project_tools_loader.py`).

Example tool module:

```python
from agents import function_tool
from utils import tool_effects as effects
from utils.tool_isolation import WORKSPACE

@function_tool
def word_count(path: str) -> str:
    """Count words in a workspace text file."""
    ...

TOOL_ISOLATION = {"word_count": WORKSPACE}
TOOL_EFFECTS = {"word_count": effects.read("path")}
TOOL_REQUIREMENTS = {}
```

`examples/coder/tools/`, `examples/video-editor/tools/`, `examples/windows-computer-use/tools/` and `examples/context-review/tools/` are project tools. They execute in the **server process** with the space's filesystem rights: only reviewed, trusted code belongs here. The actions still pass the action policy through their declared effects. Private systems built in the web chat cannot import project tools (`src/grid/core/system_store.py`).

## <a id="tool-packages"></a>Tool packages (generated/untrusted Python)

A tool package is a directory of Python modules with `@tool` functions, `test_*.py` beside them and an optional pinned `requirements.txt`. The server never imports it: it reads it with `ast` for checks, copies it with the runtime (`grid_tool.py`) into the user's container, installs pinned requirements, and starts it there as an MCP server; every call passes the action policy (`src/grid/core/tool_packages/__init__.py`).

```python
# tools/words/word_tools.py
from grid_tool import tool

@tool(read_only=True)
def word_count(path: str, unique: bool = False) -> dict:
    """Count words in a workspace file.

    Args:
        path: file relative to the workspace
        unique: count distinct words
    """
    ...
```

```python
# tools/words/test_word_tools.py
from word_tools import word_count

def test_count(tmp_path):
    p = tmp_path / "a.txt"; p.write_text("a b a")
    assert word_count(str(p))["words"] == 3
```

Declare it as a single MCP tool (`type: mcp, tool_package: tools/words`) or expose individual functions to individual agents (`type: function, name: word_count, tool_package: tools/words`). One package is capped at 60 files, 512 KiB per file, 2 MiB total; requirements must be pinned to one version. Tests run offline in a throwaway container (`builder_test_tools`); on a one-user server without isolation the package may run from a host cache (`~/.grid/tool-packages`). See `src/grid/tools/system_builder_tools.py` for `builder_test_tools`.

## <a id="catalog"></a>Shared tool catalog

Tools loaded from `src/grid/tools/*.py` (module → tools):

| Module | Tools | Notes |
|---|---|---|
| `file_tools` | `file_read`, `file_write`, `file_append`, `file_list`, `file_search`, `file_content_search`, `file_edit_patch`, `file_replace`, `file_delete` | workspace-confined; read/write effects by path argument |
| `git_tools` | `git_log` | reads history; needs `git` on PATH; container isolation |
| `beads_tools` | `beads_init`, `beads_ready`, `beads_list`, `beads_create`, `beads_show`, `beads_update`, `beads_close`, `beads_sync`, `beads_dep`, `beads_plan`, `beads_log_append`, `beads_log_read` | built-in SQLite tracker (`.grid/tracker/tracker.sqlite3`) |
| `codegraph_tools` | `init_codegraph`, `codegraph_search`, `codegraph_context`, `codegraph_callers`, `codegraph_callees`, `codegraph_impact`, `codegraph_node`, `codegraph_files`, `codegraph_status`, `codegraph_reindex` | in-process code index (`.grid/codeindex.db`); group key `codegraph` |
| `memory_tools` | `memory_recall`, `memory_remember`, `memory_overview`, `memory_forget` | workspace/user memory; recall is untrusted read |
| `project_tools` | `project_list`, `project_get`, `project_ensure`, `project_add_notes`, `project_instructions_propose` | web chat user projects; proposals only |
| `system_access_tools` | `systems_list`, `system_delegate` | key agent only; delegate target's full tools run |
| `orchestrator_tools` | `orchestrate` | dynamic subagents; executor model options in `ToolConfig` |
| `parallel_tools` | `parallel` | concurrent independent calls; limit `max_parallel` |
| `lazy_tools` | `lazy_catalog`, `lazy_list`, `lazy_get`, `lazy_preview`, `lazy_create`, `lazy_update`, `lazy_cancel` | background lazy tasks; `create/update/cancel` wake the service |
| `control_tools` | `control_begin`, `control_diff`, `control_revert`, `control_trial`, `control_scenarios`, `control_submit`, `control_status`, `control_tasks`, `control_take_task` | evolution workshop only; requires `grid.workshop=true` marker |
| `device_tools` | `devices`, `device_look`, `device_do`, `device_run`, `device_start`, `device_stop` | user PCs/phones and browser machines; results are untrusted content |
| `history_tools` | `chat_history` | user's own chats for review tasks |
| `message_tools` | `say_public` | subagents publicly speak during a run (also injected automatically into dynamic agents) |
| `ui_tools` | `present_ui` | validated declarative UI document in the answer |
| `vision_tools` | `crop_image` | crop a screenshot to zoom in |
| `system_builder_tools` | `builder_catalog`, `builder_tool_set`, `builder_read`, `builder_check`, `builder_create`, `builder_write`, `builder_write_files`, `builder_delete`, `builder_describe`, `builder_test_tools`, `builder_evaluate`, `builder_fork`, `builder_compare` | systems store only; admin/user ownership enforced by `BuilderAccess` |
| `grid_systems_tools` | `grid_systems_catalog`, `grid_check_system` | system catalog/health checks |

Project tools live with their systems and are not in this table: `examples/coder/tools` (bash, file_edit/file_read/file_write/file_append, glob_tool, grep_tool, web_search, web_fetch, notebook_*, todo_*, workspace_overview), `examples/video-editor/tools` (`video_probe`, `video_sample_frames`, `video_detect_scenes`, `video_create_annotation_template`, `video_build_cutlist`, `video_make_preview`, `video_write_srt`, `video_render_cutlist`, `video_concat`, `video_export_review_report`, `list_files`, `read_file`, `write_file`), `examples/windows-computer-use/tools` (`perceive`, `click`, `type_into`, `hotkey`, `scroll`, `drag`, `list_windows`, `focus_window`, `active_window`, `scratchpad_write/read/append`), `examples/context-review/tools` (`propose_change`, `save_triage_report`, `read_recent_logs`).

## <a id="mcp"></a>MCP

Grid is an MCP **client** for configured servers and a minimal MCP **server** for Codex workers.

Client side:

- `type: mcp` + `server_command` starts a stdio MCP server; `env_vars` are passed; `add_working_directory` appends the run's workspace; `prompt_addition` is added to the agent's instructions when the tool is declared; `settings.mcp_enabled` (and per-agent `mcp_enabled`) must be true.
- A server that fails to start marks its requested tools unavailable; config health reports missing tools/servers (`src/grid/core/managers/mcp_manager.py`, `src/grid/core/factory/mcp.py`).
- An operator can classify MCP tool names by effect: `tool_effects: {"codegraph_*": read}` in the action policy; undeclared MCP tools are `unknown` and normally judged.
- `codegraph` is special: an old `type: mcp, server_command: [..., "-m", "core.codeindex.mcp", ...]` declaration is recognized and answered in process by native tools; no child is spawned.
- Tool packages are exposed over MCP on stdio from the container (`grid_tool.py serve <package>`).

Server side for external coding agents:

```bash
grid serve-mcp --config config.yaml --tools-dir examples/coder/tools --provider opencode \
  --workdir /path/to/repo --max-concurrency 4 --default-timeout 300 --max-timeout 900
```

This stdio MCP server (`apps/cli/grid_mcp.py`, `MCP` server name `grid-codex-workers`) provides `grid_get_system` (model keys, worker tools, limits, two-step launch contract), `grid_start_agent(model, task, tools, timeout_seconds?)`, `grid_get_agents`, `grid_wait_agents`, `grid_interrupt_agent`. It lets Codex start Grid worker agents in the background. For other external clients, `python -m core.codeindex.mcp --path .` serves the CodeGraph index; it uses the interpreter that can import `core`.

## <a id="agent-tools"></a>Agent tools and orchestration

- `type: agent` — starts a configured agent (see `src/grid/schemas/schemas.py::ToolConfig`: `target_agent`, `context_strategy`, `context_depth`, `include_tool_history`). A subagent's prose is only a tool result; `say_public` is the way it speaks to people (injected automatically for dynamic agents).
- `orchestrate` — the caller creates a worker at runtime: task, system prompt and allowed tools. Configuration on the tool: `models` (ordered fallback chain), `tiers` (named chains, selected by `tier`), `model_choice` (allow `model` key selection, listed in instructions), `min_timeout_seconds` (default 600), `max_timeout_seconds`, `resume_compact_tokens` (default 50,000). The worker has no configured agent and cannot be routed to by users; the caller receives status/usage/resume info.
- `parallel` — `parallel(calls=[{tool, arguments, write_paths}])` runs independent calls concurrently (`max_parallel`, default 4); use disjoint `write_paths`; do not use for steps that depend on each other.
- Cross-system `system_delegate` is described in [systems.md](systems.md#delegation); it is restricted to the top-level key agent and never available to subagents or dynamic executors.
- `control_*` tools require a workshop clone; they never expose Docker or host commands to the model.

## <a id="policy"></a>Effects and the action policy

Every mediated call (function tool, delegation, MCP tool) is routed before it runs. Declare an effect per tool in its module (`TOOL_EFFECTS`); a tool that declares nothing is `unknown` and normally judged. Effect kinds (`src/grid/utils/tool_effects.py`): `read`, `write`, `exec`, `egress`, `external`, `delegate`.

- Policy is configured in `routing.yaml` (`settings.action_policy`) or a system config; modes `off`, `shadow`, `enforce`. In `enforce` only `allow` runs; blocks are fail-closed (`src/grid/core/action_policy.py`).
- User filter routes per effect: `allow`, `judge` (validator model asks "would this cause harm the user did not agree to?"), `review` (waits for a person), `deny`; `protected` covers secret/protected paths; `follow_flows` tracks untrusted input and secret reads. Delegation always runs and the started agent is judged call by call.
- Policy files: shared `policies/action-policy.yaml`; system add-on via `settings.action_policy.system_file` (e.g. `examples/coder/action-policy.yaml`, `examples/coordinator-pipeline/action-policy.yaml`).
- Private user systems cannot set policy filters, protected paths or tool effects (`src/grid/core/system_store.py::privatize_document`); their MCP tools are judged unless the operator declared them.
- Focused checks: `python -m pytest tests/test_action_policy.py -q`; `ACTION_POLICY.md` documents rules and filters.

## <a id="testing"></a>Testing tools

```bash
# project tool smoke test (coder example)
cd examples/coder && python test_tools.py
# shared registry / backend health
python -m pytest tests/test_tool_check.py tests/test_tool_backends.py tests/test_backend_report.py -q
# tool packages and system builder
python -m pytest tests/test_tool_packages.py tests/test_system_builder.py tests/test_system_quality.py tests/test_system_hub.py -q
# action policy
python -m pytest tests/test_action_policy.py -q
```

Tests that need Docker (`test_tool_packages.py` sandbox integration) use the `grid-agent:latest` image when installed; otherwise they skip. Tool packages carry their own `test_*.py`, run by `builder_test_tools` in a network-disabled container. Health reports (`python scripts/portability_check.py`, `tool_check`) show missing external programs through `TOOL_REQUIREMENTS`.
