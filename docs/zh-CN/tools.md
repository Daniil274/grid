# 工具

[English](../en/tools.md) · [Русский](../ru/tools.md) · [简体中文](../zh-CN/tools.md)

工具是智能体调用的接口。Grid 加载 Python 函数工具（共享、项目或工具包）、MCP 服务器，以及作为工具暴露的其他已配置智能体。启用动作策略后每次调用都会经过检查；工具要声明自己在做什么，而不是靠名字猜测（`src/grid/utils/tool_effects.py`）。

目录：[在配置中声明](#declaration) · [共享注册表](#registry) · [项目工具](#project-tools) · [工具包](#tool-packages) · [共享工具目录](#catalog) · [MCP](#mcp) · [智能体工具与编排](#agent-tools) · [效果与策略](#policy) · [测试](#testing)

## <a id="declaration"></a>在 `config.yaml` 中声明工具

智能体可调用的每个工具都必须在 `tools:` 下声明；智能体的 `tools:` 列表引用该节的键。模式见 `src/grid/schemas/schemas.py::ToolConfig`：

```yaml
tools:
  # 1. 共享函数工具（src/grid/tools/*_tools.py 注册表）
  file_read:
    type: function
    description: "读取工作区文件"
  codegraph:                    # TOOL_GROUPS 展开为全部 codegraph_*
    type: function

  # 2. 项目工具（来自 settings.project_tools.tools_directory）
  bash_tool:
    type: function

  # 3. 工具包函数（在用户容器中运行）
  word_count:
    type: function
    name: word_count
    tool_package: tools/words

  # 4. 整个工具包作为一个 MCP 服务器
  words:
    type: mcp
    tool_package: tools/words
    description: "统计并比较工作区文件中的单词"

  # 5. 通过 stdio 的外部 MCP 服务器
  terminal:
    type: mcp
    server_command: ["npx", "@modelcontextprotocol/server-filesystem", "/workspace"]
    env_vars:
      MCP_LOG_LEVEL: "info"
    add_working_directory: true
    prompt_addition: "使用此服务器访问文件系统。"

  # 6. 另一个已配置智能体作为工具
  call_reviewer:
    type: agent
    name: call_reviewer
    target_agent: reviewer
    description: "请审查智能体检查某项发现。"
    context_strategy: minimal
    include_tool_history: false

  # 7. 编排 / 并行原语
  orchestrate:
    type: function
  parallel:
    type: function
    max_parallel: 4
```

常用全局设置：`settings.mcp_enabled`（MCP 总开关）、`settings.max_tool_output_tokens` / `max_tool_output`、`settings.tools_common_rules`（附加的工具使用提示）、`settings.project_tools`（见下文）。

## <a id="registry"></a>共享工具注册表

`src/grid/tools/function_tools.py` 自动发现每个 `src/grid/tools/*_tools.py` 模块并加载其 `FOO_TOOLS` 字典（`FOO` 为模块名大写）。`file_tools` 与 `git_tools` 立即加载，其余懒加载。模块声明：

- `*_TOOLS` — 暴露给配置的 `{名称: FunctionTool}`；
- `TOOL_GROUPS` — 可选组键，展开为工具列表（如 `{"codegraph": [...]}`）；
- `TOOL_EFFECTS` — 给动作策略的效果（`read`、`write`、`exec`、`egress`、`external`、`delegate`；可带路径/命令参数名）；
- `TOOL_ISOLATION` — 执行位置（`workspace`、`container`、`systems`，来自 `utils.tool_isolation`）；
- `TOOL_REQUIREMENTS` — 健康检查所需外部程序/后端（`utils.tool_requirements.Requires`）；
- `TOOL_EXECUTES_ON_DEVICE` — 在对话设备而非服务器运行的工具；
- `TOOL_BACKENDS` — 供健康报告使用的执行器信息。

新增共享工具：创建 `src/grid/tools/<name>_tools.py`，用 `agents` 的 `@function_tool` 装饰函数，导出 `NAME_TOOLS`，声明效果与隔离。验证：`python -m pytest tests/test_tool_check.py tests/test_tool_backends.py -q`。

## <a id="project-tools"></a>项目工具

项目工具是系统目录中的 Python 模块（通常为 `./tools`），系统加载时导入服务器进程。在 `config.yaml` 中启用：

```yaml
settings:
  project_tools:
    enabled: true
    tools_directory: "./tools"
    base_tools: []          # 可选的额外共享工具名
```

加载器扫描 `tools_directory` 中的 `*.py`（跳过 `_` 开头），导入模块并注册符合以下条件的函数：`agents` 的 `FunctionTool`、带包装属性的可调用对象，或定义于该模块的可调用对象。它还收集 `TOOL_REQUIREMENTS`、`TOOL_ISOLATION`、`TOOL_EFFECTS` 与 `TOOL_EXECUTES_ON_DEVICE`。与顶层包重名的模块会用唯一内部名称导入，因此一个进程可同时加载多个系统（`src/grid/core/managers/project_tools_loader.py`）。

示例模块：

```python
from agents import function_tool
from utils import tool_effects as effects
from utils.tool_isolation import WORKSPACE

@function_tool
def word_count(path: str) -> str:
    """统计工作区文本文件中的单词数。"""
    ...

TOOL_ISOLATION = {"word_count": WORKSPACE}
TOOL_EFFECTS = {"word_count": effects.read("path")}
TOOL_REQUIREMENTS = {}
```

`examples/coder/tools/`、`examples/video-editor/tools/`、`examples/windows-computer-use/tools/`、`examples/context-review/tools/` 是项目工具。它们在**服务器进程**中执行，拥有空间文件系统权限：这里只放已审查的可信代码。调用仍通过声明的效果接受动作策略检查。Web 对话中创建的私有系统不能导入项目工具（`src/grid/core/system_store.py`）。

## <a id="tool-packages"></a>工具包（生成/不可信 Python）

工具包是包含 `@tool` 函数的 Python 模块目录，旁边有 `test_*.py`，可选固定版本的 `requirements.txt`。服务器从不导入它：用 `ast` 检查，与运行时（`grid_tool.py`）一起复制到用户容器，安装固定依赖并以 MCP 服务器运行；每次调用都经过动作策略（`src/grid/core/tool_packages/__init__.py`）。

```python
# tools/words/word_tools.py
from grid_tool import tool

@tool(read_only=True)
def word_count(path: str, unique: bool = False) -> dict:
    """统计工作区文件中的单词。

    Args:
        path: 相对工作区的文件
        unique: 是否只统计不同单词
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

可作为一个 MCP 工具声明（`type: mcp, tool_package: tools/words`），也可把单个函数暴露给单个智能体（`type: function, name: word_count, tool_package: tools/words`）。包限制：60 个文件、单文件 512 KiB、总计 2 MiB；依赖必须固定单一版本。测试在一次性离线容器内运行（`builder_test_tools`）；在无隔离的单用户服务器上，包可从宿主缓存（`~/.grid/tool-packages`）运行。

## <a id="catalog"></a>共享工具目录

来自 `src/grid/tools/*.py` 的工具（模块 → 工具）：

| 模块 | 工具 | 说明 |
|---|---|---|
| `file_tools` | `file_read`, `file_write`, `file_append`, `file_list`, `file_search`, `file_content_search`, `file_edit_patch`, `file_replace`, `file_delete` | 限制在工作区；按路径参数判定读写 |
| `git_tools` | `git_log` | 读取历史；需要 `PATH` 中的 `git`；容器隔离 |
| `beads_tools` | `beads_init`, `beads_ready`, `beads_list`, `beads_create`, `beads_show`, `beads_update`, `beads_close`, `beads_sync`, `beads_dep`, `beads_plan`, `beads_log_append`, `beads_log_read` | 内置 SQLite 跟踪器（`.grid/tracker/tracker.sqlite3`） |
| `codegraph_tools` | `init_codegraph`, `codegraph_search`, `codegraph_context`, `codegraph_callers`, `codegraph_callees`, `codegraph_impact`, `codegraph_node`, `codegraph_files`, `codegraph_status`, `codegraph_reindex` | 进程内代码索引（`.grid/codeindex.db`）；组键 `codegraph` |
| `memory_tools` | `memory_recall`, `memory_remember`, `memory_overview`, `memory_forget` | 工作区/用户记忆；recall 是不可信读取 |
| `project_tools` | `project_list`, `project_get`, `project_ensure`, `project_add_notes`, `project_instructions_propose` | Web 对话用户项目；只提交提案 |
| `system_access_tools` | `systems_list`, `system_delegate` | 仅关键智能体；目标以其完整工具运行 |
| `orchestrator_tools` | `orchestrate` | 动态子智能体；模型选项在 `ToolConfig` |
| `parallel_tools` | `parallel` | 并发独立调用；上限 `max_parallel` |
| `lazy_tools` | `lazy_catalog`, `lazy_list`, `lazy_get`, `lazy_preview`, `lazy_create`, `lazy_update`, `lazy_cancel` | 后台 lazy 任务；create/update/cancel 唤醒服务 |
| `control_tools` | `control_begin`, `control_diff`, `control_revert`, `control_trial`, `control_scenarios`, `control_submit`, `control_status`, `control_tasks`, `control_take_task` | 仅演进工坊；需要 `grid.workshop=true` 标记 |
| `device_tools` | `devices`, `device_look`, `device_do`, `device_run`, `device_start`, `device_stop` | 用户 PC/手机与浏览器机器；结果不可信 |
| `history_tools` | `chat_history` | 用户自己的对话，供审查任务使用 |
| `message_tools` | `say_public` | 子智能体在运行中公开发言（动态智能体自动注入） |
| `ui_tools` | `present_ui` | 在回答中放置经校验的声明式 UI 文档 |
| `vision_tools` | `crop_image` | 裁剪截图以放大查看 |
| `system_builder_tools` | `builder_catalog`, `builder_tool_set`, `builder_read`, `builder_check`, `builder_create`, `builder_write`, `builder_write_files`, `builder_delete`, `builder_describe`, `builder_test_tools`, `builder_evaluate`, `builder_fork`, `builder_compare` | 仅系统仓库；通过 `BuilderAccess` 校验所有者/管理员权限 |
| `grid_systems_tools` | `grid_systems_catalog`, `grid_check_system` | 系统目录与健康检查 |

项目工具随系统存放，不在上表：`examples/coder/tools`（bash、file_edit/file_read/file_write/file_append、glob_tool、grep_tool、web_search、web_fetch、notebook_*、todo_*、workspace_overview）、`examples/video-editor/tools`（`video_probe`、`video_sample_frames`、`video_detect_scenes`、`video_create_annotation_template`、`video_build_cutlist`、`video_make_preview`、`video_write_srt`、`video_render_cutlist`、`video_concat`、`video_export_review_report`、`list_files`、`read_file`、`write_file`）、`examples/windows-computer-use/tools`（`perceive`、`click`、`type_into`、`hotkey`、`scroll`、`drag`、`list_windows`、`focus_window`、`active_window`、`scratchpad_write/read/append`）、`examples/context-review/tools`（`propose_change`、`save_triage_report`、`read_recent_logs`）。

## <a id="mcp"></a>MCP

Grid 既是已配置服务器的 MCP **客户端**，也是 Codex 工作者的最小 MCP **服务器**。

客户端：

- `type: mcp` + `server_command` 启动 stdio MCP 服务器；`env_vars` 传入；`add_working_directory` 追加本次运行的工作区；声明工具时 `prompt_addition` 加入智能体指令；`settings.mcp_enabled`（及智能体的 `mcp_enabled`）必须为真。
- 启动失败的服务器会把所需工具标为不可用；配置健康检查报告缺失工具/服务器（`src/grid/core/managers/mcp_manager.py`、`src/grid/core/factory/mcp.py`）。
- 操作者可在动作策略中用 `tool_effects: {"codegraph_*": read}` 给 MCP 工具名指定效果；未声明的 MCP 工具为 `unknown`，通常由策略判断。
- `codegraph` 特殊：旧的 `type: mcp, server_command: [..., "-m", "core.codeindex.mcp", ...]` 声明会被识别并由进程内原生工具回答，不再启动子进程。
- 工具包在容器中通过 stdio MCP 暴露（`grid_tool.py serve <package>`）。

面向外部编码智能体的服务器端：

```bash
grid serve-mcp --config config.yaml --tools-dir examples/coder/tools --provider opencode \
  --workdir /path/to/repo --max-concurrency 4 --default-timeout 300 --max-timeout 900
```

这个 stdio MCP 服务器（`apps/cli/grid_mcp.py`，服务器名 `grid-codex-workers`）提供 `grid_get_system`（模型键、工作者工具、限制、两步启动契约）、`grid_start_agent(model, task, tools, timeout_seconds?)`、`grid_get_agents`、`grid_wait_agents`、`grid_interrupt_agent`，让 Codex 在后台启动 Grid 工作者智能体。其他外部客户端可用 `python -m core.codeindex.mcp --path .` 获取 CodeGraph 索引；需使用能导入 `core` 的解释器。

## <a id="agent-tools"></a>智能体工具与编排

- `type: agent` — 启动已配置智能体（`src/grid/schemas/schemas.py::ToolConfig`：`target_agent`、`context_strategy`、`context_depth`、`include_tool_history`）。子智能体的正文只是工具结果；`say_public` 是它对人们说话的方式（动态智能体自动注入）。
- `orchestrate` — 调用方在运行时创建工作者的任务、系统提示与允许工具。工具配置：`models`（有序回退链）、`tiers`（按 `tier` 选择的命名链）、`model_choice`（允许选择 `model` 键，列表写入指令）、`min_timeout_seconds`（默认 600）、`max_timeout_seconds`、`resume_compact_tokens`（默认 50,000）。工作者没有已配置智能体，用户无法通过路由器选择它；调用方获得状态/用量/resume 信息。
- `parallel` — `parallel(calls=[{tool, arguments, write_paths}])` 并发运行独立调用（`max_parallel`，默认 4）；使用互不相交的 `write_paths`；不要用于有依赖的步骤。
- 跨系统 `system_delegate` 见 [systems.md](systems.md#delegation)；仅顶层关键智能体可用，永远不提供给子智能体或动态执行者。
- `control_*` 需要工坊克隆；它们从不向模型暴露 Docker 或宿主命令。

## <a id="policy"></a>效果与动作策略

每个受控调用（函数工具、委派、MCP 工具）在执行前都会路由。效果在工具模块中声明（`TOOL_EFFECTS`）；未声明的工具为 `unknown`，通常会被策略判断。效果类型（`src/grid/utils/tool_effects.py`）：`read`、`write`、`exec`、`egress`、`external`、`delegate`。

- 策略在 `routing.yaml`（`settings.action_policy`）或系统配置中设置；模式 `off`、`shadow`、`enforce`。`enforce` 下只执行 `allow`；阻断为失败即关闭（`src/grid/core/action_policy.py`）。
- 用户过滤器按效果路由：`allow`、`judge`（校验模型判断是否造成用户未同意的伤害）、`review`（等待人工）、`deny`；`protected` 覆盖密钥/受保护路径；`follow_flows` 跟踪不可信输入与密钥读取。委派总是执行，启动的智能体逐调用受审。
- 策略文件：共享 `policies/action-policy.yaml`；系统补充通过 `settings.action_policy.system_file`（如 `examples/coder/action-policy.yaml`、`examples/coordinator-pipeline/action-policy.yaml`）。
- 用户私有系统不能更改策略过滤器、受保护路径或工具效果（`src/grid/core/system_store.py::privatize_document`）；除非操作者声明，其 MCP 工具由策略判断。
- 定向检查：`python -m pytest tests/test_action_policy.py -q`；规则与过滤器见 `ACTION_POLICY.md`。

## <a id="testing"></a>测试工具

```bash
# 项目工具冒烟测试（coder 示例）
cd examples/coder && python test_tools.py
# 共享注册表 / 后端健康
python -m pytest tests/test_tool_check.py tests/test_tool_backends.py tests/test_backend_report.py -q
# 工具包与系统构建器
python -m pytest tests/test_tool_packages.py tests/test_system_builder.py tests/test_system_quality.py tests/test_system_hub.py -q
# 动作策略
python -m pytest tests/test_action_policy.py -q
```

需要 Docker 的测试（`test_tool_packages.py` 沙箱集成）在安装 `grid-agent:latest` 镜像时使用它，否则跳过。工具包自带 `test_*.py`，由 `builder_test_tools` 在断网容器中运行。健康报告（`python scripts/portability_check.py`、`tool_check`）通过 `TOOL_REQUIREMENTS` 显示缺失的外部程序。
