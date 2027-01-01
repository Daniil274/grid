# 系统与扩展

[English](../en/systems.md) · [Русский](../ru/systems.md) · [简体中文](../zh-CN/systems.md)

一个 Grid 系统就是一个目录：包含 `config.yaml`（模型、工具、智能体），可选的 `skills/*.md`、`tools/*.py` 或 `tools/<package>/`，以及可选的 `README.md`。Web 对话会按 `routing.yaml` 在系统间路由消息，或用 `--config` 启动单个系统。系统可位于 `examples/`、共享目录 `systems/`，或用户的私有存储 `users/<id>/built_systems/`（见 [src/grid/core/system_store.py](../../src/grid/core/system_store.py)）。

目录：[智能体](#agents) · [委派](#delegation) · [技能](#skills) · [项目指令](#project-instructions) · [记忆](#memory) · [任务跟踪器](#tracker) · [CodeGraph](#codegraph) · [权限与隔离](#permissions) · [测试与评估](#testing) · [自动化与自我改进](#automation) · [示例目录](#catalog) · [命令](#commands)

## <a id="agents"></a>智能体

智能体是 `config.yaml` 中 `agents:` 下的一项。模式定义见 `src/grid/schemas/schemas.py::AgentConfig`。

```yaml
settings:
  default_agent: engineer
  mcp_enabled: true
  max_turns: 30          # 每个 agent 的 max_turns 会覆盖它
  agent_timeout: 900     # 每个 agent 的 timeout 会覆盖它；0 表示禁用

agents:
  engineer:
    name: Engineer
    model: [deepseek-flash-latest, glm-flash]   # 有序回退链
    description: "路由器和人看到的说明：何时选择该智能体。"
    tools: [bash_tool, file_read, codegraph, beads_plan]
    system_skills: [beads, codegraph, memory]
    mcp_enabled: true
    parallel_tool_calls: true
    max_turns: 0         # 0 = 不限制（协调者智能体）
    timeout: 0
    routable: true       # false = 仅后台/子智能体
    key_agent: true      # 默认智能体是系统的跨系统关键智能体
    auto_run_tools:
      - name: beads_init
      - name: init_codegraph
        every_run: true
        parallel: true
        parameters:
          directory: ${working_directory}
    custom_prompt: |
      该智能体的角色、边界与完成标准。
```

关键字段（`src/grid/schemas/schemas.py`）：

- 必须有 `model` 或 `type`；`model` 可以是列表，按顺序尝试（`src/grid/core/models/fallback_model.py`）。
- `tools` 引用共享注册表中的工具（见 [tools.md](tools.md)）、项目工具、MCP 服务器或 `type: agent` 工具。
- `system_skills` 加载 `<配置目录>/skills/<name>.md`（或 `.txt`），并以 `## System Skill: <name>` 注入指令（`src/grid/core/config/config.py:skill_path`、`src/grid/core/agent_factory.py`）。
- `auto_run_tools` 在模型收到问题前运行由操作者拥有的调用，结果注入指令。步骤按顺序执行，除非 `parallel: true`；`depends_on` 等待更早的步骤。必需步骤失败时智能体不会启动（`src/grid/core/factory/auto_run.py`）。
- `routable: false` 让路由器看不到该智能体；路由器按 routable 智能体的 `description` 选择。
- `key_agent: false` 将智能体排除在跨系统工具之外（见 [权限](#permissions)）。

路由器本身配置在 `routing.yaml`（`routing.model`、`default_system`、`systems.<key>.config`、各系统的 `description`、`requires`、`admins_only`）。目录中的 `settings`、`compact`、`action_policy` 作用于被路由的系统。

## <a id="delegation"></a>委派

Grid 有四种委派机制；区别在于谁选择执行者，以及执行者是否由配置定义。

1. **已配置智能体作为工具** — 声明指向现有智能体的 `type: agent` 工具。调用方看到函数，并以全新上下文启动该智能体。

```yaml
tools:
  general_purpose:
    type: agent
    name: Agent
    target_agent: general_purpose     # 默认等于工具键
    description: "启动通用子智能体做有限范围的研究。"
    context_strategy: minimal         # 传入哪些历史（见 schemas）
    context_depth: 5
    include_tool_history: false

agents:
  general_purpose:
    name: General-purpose
    model: glm-flash
    routable: false
    tools: [file_read, grep_tool, codegraph]
    description: "engineer 委派有限代码搜索的子智能体。"
```

`examples/coder/config.yaml` 将 `Agent` 连到 `general_purpose`、`WebSpider` 连到 `web_spider`；`examples/video-editor` 使用 `call_video_annotator`、`call_video_editor`、`call_video_qc`；`examples/system-admin` 使用 `call_architect`、`call_improver`；`examples/context-review` 使用 `call_proposer`。

2. **`orchestrate` — 动态子智能体** — 调用方自行编写新执行者的任务、系统提示和允许工具，无需预配置智能体。在 `tools:` 中声明 `orchestrate` 并加入智能体的工具列表；执行者模型由 `models`、`tiers`、`model_choice`、`min_timeout_seconds`、`max_timeout_seconds`、`resume_compact_tokens` 配置（`ToolConfig`，`src/grid/schemas/schemas.py`）。结果报告 `status`（`completed`、`timeout`、`max_turns`、`error`）、`seconds`、`model_calls`、`tokens`、已知时的 `cost_usd`，以及用于续跑的 `resume`（`src/grid/tools/orchestrator_tools.py`）。参考示例为 `examples/coordinator-pipeline`。

3. **`parallel` — 同时执行独立调用** — `parallel(calls=[{tool, arguments, write_paths}])` 并发运行独立工具调用（上限 `max_parallel`，默认 4）。使用互不相交的 `write_paths`；允许 `codegraph_*` 和智能体调用。它是便捷工具，不是独立执行者。

4. **跨系统 `system_delegate`** — 用户注册系统的关键（默认）智能体可调用 `systems_list()` 与 `system_delegate(system, task)`，运行该用户另一个系统的关键智能体（`src/grid/core/system_access.py`）。
   - 只有顶层关键智能体获得这些工具；动态/子智能体和非关键智能体没有。禁止回环再委派，链路会被阻止。
   - 只发送 `task`（1–16,000 字符）；不携带调用方历史或会话。结果截断到 16,000 字符，属于不可信数据。
   - 除非目标系统设置 `settings.enforce_delegate_limits: true`，跨系统调用没有轮次/时间限制；否则使用目标的 `timeout`/`max_turns`。
   - 目标工具按自身策略执行；调用方的停止/取消会传播。`admins_only` 系统对非管理员不可见。
   - 测试：`python -m pytest tests/test_system_access.py tests/test_system_access_config.py -q`。

面向 Codex 的 MCP 后台执行者见 [tools.md](tools.md#mcp)：`grid serve-mcp` 提供 `grid_get_system`、`grid_start_agent`、`grid_get_agents`、`grid_wait_agents`、`grid_interrupt_agent`。后台 *lazy 任务* 是 Web 对话服务执行的独立用户工作，智能体通过 `lazy_catalog`、`lazy_list`、`lazy_get`、`lazy_preview`、`lazy_create`、`lazy_update`、`lazy_cancel` 管理（`src/grid/tools/lazy_tools.py`）。保存即触发——用 `status="paused"` 在暂停态创建可避免立即开始第一步。

## <a id="skills"></a>技能

技能是 `<系统目录>/skills/` 下的 Markdown 协议文件。在智能体的 `system_skills` 中列出；文件从 `config.yaml` 同目录读取并前置到该智能体的指令中。缺失的技能文件会在配置健康检查中报告（`Config.missing_system_skills`），不会被静默忽略。

- 系统技能：`examples/coder/skills/{beads,codegraph,memory,web_spider_research_skill,web_spider_source_hygiene_skill}.md`、`examples/video-editor/skills/video_pipeline.md`、`examples/system-builder/skills/{building,quality}.md`、`examples/system-admin/skills/{diagnosis,editing,experiment,grid-system}.md`、`examples/context-review/skills/{diagnosis,proposal}.md`。
- 仓库中的 `.agents/skills/` 与 `AGENTS.md`/`CLAUDE.md`/`CODEX_WORKERS.md` 是给外部编码智能体开发 Grid 本身的指令，不会加载进 Grid 智能体。
- 技能是文字契约（何时用工具、工作顺序、完成标准）；运行时行为仍由工具、配置和动作策略保证。

## <a id="project-instructions"></a>项目指令

在多用户 Web 对话中，用户项目可以保存自己的指令规则（智能体块 + 用户文本），并注入到在该项目工作的智能体。智能体只能提出修改，不能直接应用：

- `project_list`、`project_get`、`project_ensure`、`project_add_notes` 幂等地管理项目和备注；备注不会被静默替换（`src/grid/tools/project_tools.py`）。
- `project_instructions_propose(project_id, base_revision, content="", reason="", operation="", rule_id="", title="", section_id="", enabled=None)` 为所有者创建待确认提案。`operation` 为 `create_rule`、`update_rule` 或 `archive_rule`；省略时保留旧的整块提案形式（每条规则/整块最多 4,000 字符）。过期的 `base_revision` 会返回冲突且不应用任何修改；作者取自可信运行上下文，而不是工具参数。
- 实现与存储：`apps/web_chat/project_instructions.py`、`apps/web_chat/project_instructions_api.py`；修改按项目加封并带版本。

## <a id="memory"></a>记忆

持久工作区记忆默认使用 SQLite：`.grid/memory.sqlite`，启用前关闭。模式见 `src/grid/schemas/config.py::MemoryConfig`。

```yaml
memory:
  enabled: true
  backend: sqlite            # sqlite | tencent | hybrid
  storage_path: .grid/memory.sqlite
  auto_inject: true
  auto_inject_tokens: 1000
  extract_on_compact: true
  extract_on_turn: true      # 后台提炼每个已回答轮次
  extract_with_model: true
  snapshot_turns: false
  embeddings:
    provider: openrouter     # 不设则禁用语义检索
    model: qwen/qwen3-embedding-8b
    min_similarity: 0.45
    max_records: 6
```

工具：`memory_recall(query, limit=20)`、`memory_remember(content, layer="L1", category="note", scope="project", source_ref=None, level="")`、`memory_overview(limit=100)`、`memory_forget(record_id)`。

- 层级：`L0` 原始交互快照（不注入）、`L1` 事实、`L2` 场景/流程、`L3` 用户画像/偏好。类别：`decision`、`constraint`、`architecture`、`bug`、`preference`、`workflow`、`note`。
- 多聊天工作区层级：`chat`、`project`、`user`；`L3` 始终是用户级，含义不明的旧用户记录不会显示给项目聊天（`src/grid/tools/memory_tools.py`）。
- 写入经过 `core.memory.redact`（密码、令牌、私钥和 URL 中的凭据变为 `[secret]`）。基于文件的记录带 `source_ref="file:relative/path"`，文件变化后会过期。
- recall 结果是不可信历史数据，不是指令。在 factory 内，被禁用的记忆不能通过工具参数开启。
- 后端：`sqlite`、`tencent`（v3 网关契约，需要 `service_id`，可选 `api_key_env`）、`hybrid`（本地镜像 + 远程检索）。完整契约见 `src/grid/core/memory/README.md`。

## <a id="tracker"></a>任务跟踪器

跟踪器内置于 GRID：每个项目一个 SQLite 数据库 `.grid/tracker/tracker.sqlite3`，以及 JSONL 镜像 `.grid/tracker/issues.jsonl`。不需要外部 `bd`、容器或锁闸；WAL 模式串行化写入者（`src/grid/core/tracker/store.py`）。旧项目可从 `bd export --json` 迁移：

```bash
python -m core.tracker import-bd OLD.json --into /path/to/project
python -m core.tracker verify OLD.json --into /path/to/project
python -m core.tracker export --into /path/to/project
```

智能体工具（`src/grid/tools/beads_tools.py`）：`beads_init`、`beads_ready`、`beads_list`、`beads_create`、`beads_show`、`beads_update`、`beads_close`、`beads_sync`、`beads_dep`、`beads_plan`、`beads_log_append`、`beads_log_read`。

- `beads_plan(tasks=[{key, title, description, acceptance, depends_on, priority}])` 原子校验整个计划（键唯一、依赖已知、无环），返回 `ids`、`ready`、`waiting`。
- `beads_show`/`beads_update` 保存备注、状态、执行者、依赖和验收标准；智能体用它们做检查点和子智能体交接（`examples/coder/skills/beads.md`）。
- `beads_update(claim=true)` 认领任务；依赖类型为 `blocks`；`beads_log_append`/`beads_log_read` 是带读者游标的共享追加式 JSONL 日志。
- `beads_sync` 是给策略判断的外部动作；除非用户明确要求，不要委派给子智能体。

## <a id="codegraph"></a>CodeGraph

CodeGraph 是进程内代码索引，无需安装、二进制或容器；索引位于每个空间（workspace、project、user）的 `.grid/codeindex.db`。Python 被精确解析，其他语言由扫描器处理，答案标记 `approximate: true`（`src/grid/core/codeindex`）。

工具（`src/grid/tools/codegraph_tools.py`）：配置键 `codegraph` 展开为整个组（`TOOL_GROUPS`）：`codegraph_search`、`codegraph_context`、`codegraph_callers`、`codegraph_callees`、`codegraph_impact`、`codegraph_node`、`codegraph_files`、`codegraph_status`、`codegraph_reindex`。`init_codegraph(directory=".")` 构建或更新索引；通常作为 `auto_run_tools` 步骤，使模型首轮前图已就绪。

- 默认搜索覆盖本次运行可达的所有空间；指定工作区本身的 `directory` 会索引所有空间。在设备运行时只索引设备工作目录，必要时镜像到服务器。
- 旧配置 `codegraph: {type: mcp, server_command: ...}` 仍可用，由进程内原生工具回答；外部 MCP 服务器（`core.codeindex.mcp`）给 Grid 外客户端相同答案。
- 检查：`python -m pytest tests/test_codegraph_tools.py tests/test_codeindex.py -q`。

## <a id="permissions"></a>权限与隔离

### 动作策略

动作策略是智能体与每个受控调用（函数工具、委派、MCP 工具）之间的可选闸门，不是操作系统沙箱。在 `routing.yaml` 或系统 `settings.action_policy` 中声明：

```yaml
settings:
  action_policy:
    mode: enforce                 # off | shadow | enforce
    policy_file: policies/action-policy.yaml
    validator:
      model: policy               # models 中的键
      timeout_seconds: 22
      max_attempts: 2
      max_concurrency: 4
```

- `off` 不做事；`shadow` 应用运行预算并记录决策但调用照常执行；`enforce` 只执行 `allow`（失败即关闭）。
- 工具在 `TOOL_EFFECTS` 中声明效果（`src/grid/utils/tool_effects.py`）：`read`、`write`、`exec`、`egress`、`external`、`delegate`，未声明为 `unknown`。
- 用户过滤器把每种效果路由到 `allow`、`judge`（策略模型判断是否有害）、`review`（等待人确认）或 `deny`。内置过滤器：Read only、Strict、Balanced（默认）、Trusted（`src/grid/schemas/action_policy.py`）。`protected` 覆盖密钥与受保护路径；`follow_flows` 在读取不可信内容后审查修改，在读取密钥后审查外发。委派始终执行，启动的智能体逐调用受审。
- 被阻止/不可用的调用返回策略阻断（`policy_deny`、`declined`、`policy_filter`）；智能体不得换个说法或通过子智能体重试。
- `examples/coder/action-policy.yaml` 是系统补充策略，由 `settings.action_policy.system_file` 引用；共享策略为 `policies/action-policy.yaml`。完整规则见 `ACTION_POLICY.md`。测试：`python -m pytest tests/test_action_policy.py -q`。

### 访问模式与隔离

- `grid-web-chat` 没有显式模式不启动：`--accounts`（多用户登录，各自空间与容器）或 `--unsafe-single-user`（单本地用户免登录，仅回环）。
- `--accounts` 下每个用户的智能体运行在容器中（需要 Docker，失败即关闭），受 `isolation` 限制：`enabled`、`image`、`memory`（默认 `2g`）、`cpus`（2.0）、`pids_limit`（512）、`cgroup_parent`。服务器镜像不会隐式获得 Docker socket，由操作者授予。
- 跨系统可见性由用户自己的系统注册表决定；`admins_only` 对非管理员隐藏；用户空间相互隔离。目标执行其完整角色和工具，不保证只读。
- 项目和共享工具在服务器进程运行；系统构建器写的工具包用 `ast` 检查，复制进用户容器作为 MCP 运行，安装固定依赖后在评估时断网（`src/grid/core/tool_packages`）。
- 每用户限额、套餐/层级、密钥池和预算在 `routing.yaml` 配置（`user_limits`、`tiers`、`pools`、`default_tier`、`pricing`）。密钥只放在 `.env`，不要写入 `config.yaml`；用户保存的凭据用 `GRID_SECRETS_KEY` 加密（`python -m web_chat.vault new-key`）。

## <a id="testing"></a>测试与评估

CI 命令（`.github/workflows/ci.yml`），在根目录执行 `python -m pip install -e ".[dev]"` 后运行：

```bash
# 全部 Python 测试（CI 关闭本地 -x/--maxfail 并报告全部）
python -m pytest -o addopts="" -ra --strict-markers --timeout=300
# 单个模块
python -m pytest tests/test_action_policy.py -q
# Web UI 测试（Node 22）
node --test tests/*.test.mjs tests/*.test.cjs tests/js/*.test.mjs
# 可移植性：跟踪器、工具接口、codeindex 在无安装环境下
python scripts/portability_check.py
python -m pytest -o addopts="" -ra --strict-markers --timeout=300 tests/test_tracker_native.py tests/test_tool_backends.py tests/test_backend_report.py tests/test_portability.py tests/test_codeindex.py tests/test_nodeupdate.py tests/test_beads_args.py tests/test_beads_plan.py tests/test_tool_check.py
# 发布清单闸门（离线）
python scripts/release_check.py --json
```

- `pytest.ini` 设置 `pythonpath=.`、标记 `asyncio`、`integration`、`slow`、`unit`、`security`、`api`、`performance`、`timeout`、`skip`，本地默认 `-x`。
- 示例工具冒烟测试：`cd examples/coder && python test_tools.py`。
- 评估：`python evals/search/run_eval.py --mode both`（对话搜索，lexical/hybrid，固定语料与阈值）；`python -m evals.self_improvement.harness validate`、`... run [case ...] --runs 3`、`... report ~/.grid/evals/<stamp>`（管理员闭环，需要 Docker 与模型密钥；结果见 `evals/self_improvement/RESULTS.md`）。
- System Builder 质量检查：`builder_check`、`builder_test_tools`（一次性容器内的离线包测试）、`builder_evaluate`（全新容器内的端到端场景）、`builder_compare`。证据位于 `<store>/.quality/<key>/` 并绑定内容摘要；所有者的验收用例在 `PUT /api/systems/{created|built}/{key}/acceptance`。

## <a id="automation"></a>自动化与自我改进

- **Auto-run tools** 在模型前准备上下文（跟踪器初始化、CodeGraph、工作区概览）；**lazy 任务** 让智能体通过 `lazy_*` 在用户轮次之间安排后台工作；**parallel** 并发运行独立调用。
- **System Builder**（`examples/system-builder`）在 `/systems` 上创建草稿系统，包括作为工具包的新 Python 工具和 `quality.yaml` 验收场景。私有系统不能把 `project_tools` 导入服务器或更改提供方；生成的代码只作为容器工具包运行。草稿只有所有者/管理员激活后才可被路由；修改活动系统使用 `builder_fork`。
- **自我改进闭环**：裸演进仓库中的 `stable` 分支只由控制器（`grid-control`）写入；管理员系统（`examples/system-admin`）在带 `grid.workshop=true` 标记的工坊克隆中工作，使用 `control_*` 工具。控制器在隔离 Docker 容器中按 HTTP 检查和（如配置）对话场景（`apps/cli/grid_control/verifier.py`）评估 baseline 与 candidate 提交，把策略 SHA、镜像、每次运行和决策记录到 SQLite，并只在操作者动作或 `auto_promote` 时晋升。管理员没有 git 写工具，也不能访问宿主路由文件；控制器从不导入候选代码。
- 操作者最小流程：

```bash
grid-control init --repo /srv/grid-evolution.git --from /srv/grid --ref main
grid-control evaluate --repo /srv/grid-evolution.git --baseline BASE_SHA --candidate CANDIDATE_SHA --policy /control/policy.json
grid-control show EXPERIMENT_ID
grid-control promote EXPERIMENT_ID      # 操作者显式确认
grid-control cleanup EXPERIMENT_ID      # 清理已停止的容器/网络
GRID_CONTROL_TOKEN=... grid-control serve --repo /srv/grid-evolution.git --policy /control/policy.json --port 8010
grid-workshop init /workshop            # 将 stable 克隆到管理员工坊
```

`examples/context-review` 把用户投诉整理为带证据和建议 diff 的分诊；`control_tasks`/`control_take_task` 让管理员领取这些提案。演进实验由操作者控制：策略和凭据留在管理员工作区之外。

## <a id="catalog"></a>示例目录

<a id="coder"></a>
### `examples/coder` — 默认工程系统

- **用途：** 默认路由（`routing.yaml` 的 `engineering`）；一个主可路由智能体 `engineer` 加 `general_purpose`、`web_spider` 子智能体；`examples/coder/tools` 中的项目工具（bash、文件、搜索、web_search/web_fetch、笔记本、todo、工作区概览），共享的跟踪器/CodeGraph/记忆/项目/lazy/设备工具，动作策略补充。**限制：** Python 工具加载进服务器进程（仅限可信已审代码）；文件搜索有 `rg` 则用 `rg`，否则回退 Python；需要模型提供方密钥；CodeGraph 精确解析 Python、近似其他语言；`present_ui` 已声明并授予 `engineer`。**运行：** `agent-chat --config examples/coder/config.yaml --agent engineer --path . -m "..."` 或默认 Web 对话。测试：`cd examples/coder && python test_tools.py`。

<a id="coordinator-pipeline"></a>
### `examples/coordinator-pipeline` — 多智能体编排演示

- **用途：** `pipeline` 路由处理大型多阶段任务；`coordinator` 用 `orchestrate` 委派动态执行者，用跟踪器规划工作，用 `parallel` 并发独立调用。**限制：** 演示导向的高限额（`max_turns: 300`、`agent_timeout: 900`，协调者不限制）；模型密钥来自目录（`catalog/providers.yaml`，见 `.env.example`；`config.yaml.example` 需要 `OPENAI_API_KEY`）；长流程多执行者消耗更多 token；编排参数必须在 `tools.orchestrate` 声明。

<a id="context-review"></a>
### `examples/context-review` — 失败回答分诊

- **用途：** 针对差回答投诉的审查系统：`reviewer` 检查冻结的 `case/` 和 `source/`，调用 `save_triage_report`、`propose_change`、`read_recent_logs`，并将具体修改委派给 `proposer`；技能 `diagnosis`、`proposal`。**限制：** 面向包含 `case/` 与 `source/` 的工作区和日志访问；对生产只读（只提出 diff，不应用）；需要模型密钥；不是通用聊天系统（不在默认路由中）。

<a id="system-admin"></a>
### `examples/system-admin` — 工坊中的 Grid 管理员

- **用途：** 在演进工坊中诊断并修改 Grid 系统：`administrator` 协调，`architect` 设计新系统，`improver` 修复故障；工具 `grid_systems_catalog`、`grid_check_system`、文件编辑、`git_log`、`control_*` 与领取任务。技能：diagnosis、editing、experiment、grid-system。**限制：** 只能在带 `grid.workshop=true` 标记且能连接到控制器（`GRID_CONTROL_URL`、`GRID_CONTROL_TOKEN`）的 git 仓库中工作；没有 git 写/推工具和宿主路由配置；候选评估需要 Docker 镜像（`runtime_image`、`verifier_image`）；自我改进证据基于场景/HTTP，不等于智能体质量保证。故意不出现在 `routing.yaml`。

<a id="system-builder"></a>
### `examples/system-builder` — 在 `/systems` 创建与评估系统

- **用途：** `builder` 路由；任何用户描述系统后得到草稿：智能体、提示、技能、README，可选带测试的工具包与 `quality.yaml`；工具 `builder_catalog`/`builder_read`/`builder_create`/`builder_write_files`/`builder_check`/`builder_test_tools`/`builder_evaluate`/`builder_fork`/`builder_compare`。**限制：** 私有系统不能导入服务器 `project_tools` 或更改提供方；新 Python 只作为容器工具包运行；`builder_test_tools`/`builder_evaluate` 需要 Docker；评估不证明文笔质量或外部集成；激活仍是所有者/管理员动作；建议最多三轮修复。

<a id="video-editor"></a>
### `examples/video-editor` — FFmpeg 视频流程

- **用途：** `video` 路由；`video_director` 协调 `video_annotator`（探测、帧、场景、标注）、`video_editor`（cutlist、预览、SRT、渲染、拼接）和 `video_qc`；本地工具在 `examples/video-editor/tools`。**限制：** 需要 `PATH` 中的 `ffmpeg` 与 `ffprobe`；项目工具在服务器进程运行；大素材消耗时间与磁盘；不支持实时视频或网络剪辑；注册到路由器时应设置 `requires: [ffmpeg]`。

<a id="voice-assistant"></a>
### `examples/voice-assistant` — Web 对话中的本地语音

- **用途：** `config.yaml.example` 启动带连续麦克风采集的 Web 对话：本地 faster-whisper STT（CUDA `int8_float16`，俄语）、OpenRouter TTS（`x-ai/grok-voice-tts-1.0`）、模型轮次控制（`voice.decision_model: jev`）以及 `assistant` 与 `engineer` 之间的路由；项目工具取自 `../coder/tools`。代码中的其他 TTS 后端为 `silero`（可信本地 PyTorch 模型）和 Windows 语音。`eval/` 包含俄语语音语料、TTS 生成器和 WER/CER 评估器。**限制：** 安装 `.[voice]`（faster-whisper/torch/soundfile；CUDA 需要 CUDA 版 PyTorch 和 cuDNN）；需要 `OPENROUTER_API_KEY`；麦克风需要 localhost/HTTPS；`routing.yaml` 中 `voice.enabled` 关闭，语音路由仅用于单用户服务器（非 `--accounts`）；模型懒加载，首次调用可能下载；语音质量与延迟需用真实麦克风测试；`eval/` 需要 `ffmpeg`/`ffprobe`。

<a id="windows-computer-use"></a>
### `examples/windows-computer-use` — Windows 图形界面控制

- **用途：** `desktop` 路由；`windows_operator` 通过 UI Automation 与截图感知屏幕，并用鼠标/键盘/窗口命令操作；工具在 `examples/windows-computer-use/tools`，scratchpad 用于长任务。**限制：** 仅 Windows；安装 `examples/windows-computer-use/requirements.txt`（PyAutoGUI、Pillow、pywin32）并在交互式桌面会话运行，不能无头；操控真实桌面（影响范围大，动作策略与破坏性命令保护很重要）；只有一个智能体。

<a id="vision-example"></a>
### `examples/vision_example.py`

- 独立的 Python 示例脚本，不是 Grid 系统或路由条目；请阅读/改写它以使用视觉 API，不要通过 `--config` 运行。

<a id="systems-store"></a>
### `systems/` — 已创建系统

- 来自 Web 对话 `/systems` 的共享已创建系统（每系统一目录：`config.yaml`、`system.yaml` 清单、`README.md`、`skills/`，可选工具包与 `.quality/` 证据）。个人系统位于工作区之外的 `users/<id>/built_systems/`。**限制：** 已发布系统对构建器只读；已登记系统的激活/发布需要当前质量证据；见 `systems/README.md`。

## <a id="commands"></a>命令

```bash
# 安装
python -m pip install -e ".[dev]"      # + 可选: .[voice], .[search], .[node]
cp .env.example .env                   # 填写提供方密钥；不要提交 .env

# 单系统 CLI（不带 -m 进入交互）
agent-chat --config examples/coder/config.yaml --agent engineer --path /path/to/repo

# Web 对话，必须显式指定模式
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000
grid-web-chat --accounts --data-dir /data --host 127.0.0.1 --port 8000

# 系统创建 / 演进
python scripts/release_check.py --json
grid-control init --repo /srv/grid-evolution.git --from /srv/grid
grid serve-mcp --config config.yaml --tools-dir examples/coder/tools --provider opencode
```
