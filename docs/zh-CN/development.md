# 开发

[English](../en/development.md) · [Русский](../ru/development.md) · [简体中文](../zh-CN/development.md) · [目录](README.md)

本地环境、源码地图、测试与检查、CI/CD、发布流程和 evals。部署与运维见 [deployment.md](deployment.md) 和 [maintenance.md](maintenance.md)。

## 本地环境

```bash
python -m venv .venv
. .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
cp .env.example .env
```

要求：Python 3.11+（CI 测试 3.11 和 3.12）、Git、供 `grep_tool` 使用的 ripgrep、供 JS 测试使用的 Node.js 22。`pytest.ini` 在本地遇到首批错误即停止（`-x --maxfail=2`）；CI 通过 `-o addopts=""` 覆盖。

从源码运行：

```bash
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000
agent-chat --config examples/coder/config.yaml
grid --help
grid-timeline --help
python -m context_inspector --help
```

测试或调试运行不要指向生产数据或生产 `.env`；live 检查（Docker 容器、真实 nginx、生产服务器）不属于普通改动。

## 源码地图

| 路径 | 用途 |
|---|---|
| `src/grid/core/` | 智能体核心：配置（`config/`）、工厂与回合（`factory/`）、上下文/检查点（`context.py`、`checkpoints.py`）、动作与策略（`action_policy.py`、`factory/policy.py`）、模型（`model_*`、`fallback_model.py`、`metering.py`、`pricing.py`）、记忆（`memory/`）、任务跟踪（`tracker/`）、代码索引（`codeindex/`）、工具（`tool_backends/`、`tool_packages/`）、隔离（`managers/container_manager.py`）、上下文压缩（`compact/`）、lazy 模式（`lazy/`）、追踪（`tracing/`）、设备（`devices/`）、加密（`crypto/`）、修订（`revisions.py`） |
| `src/grid/core/application/` | 应用运行时支持组装 |
| `src/grid/utils/` | 共享工具：路径（`grid_paths.py`）、受限文件（`confined_fs.py`）、进程限制（`process_limits.py`）、工具线程（`tool_threads.py`）、工具隔离（`tool_isolation.py`）、日志、文本补丁 |
| `src/grid/tools/` | 智能体工具（文件、git、搜索、记忆、追踪、设备、代码地图、UI、视觉）及其运行时（`runtime/`） |
| `src/grid/schemas/` | 配置与合约的 Pydantic schema |
| `apps/web_chat/` | Web 聊天：FastAPI/uvicorn 服务器（`server.py`、`__main__.py`）、空间（`space.py`、`spaces.py`）、账户（`accounts/`）、聊天与存储、上传、导出、搜索（`search/`）、review、Telegram（`telegram/`）、设备、语音、推送、UI JS/CSS/HTML |
| `apps/cli/agent_chat.py` | 对话 CLI（`agent-chat`），支持 `--message` 单次请求 |
| `apps/cli/grid.py` | `grid` 工具命令，包括 `grid serve-mcp` |
| `apps/cli/grid_mcp.py` | 供兼容客户端启动 Grid workers 的 MCP 服务器 |
| `apps/cli/grid_control/` | 自我改进控制器：服务、策略、验证器、实验 Docker 容器、存储 |
| `apps/cli/timeline/`、`apps/cli/context_inspector/` | 运行时间线查看器与已保存上下文检查器 |
| `apps/node/grid_node/`、`apps/node/grid_node_go/` | 设备节点（Python 侧含浏览器驱动；Go 节点） |
| `scripts/` | 离线检查与工具：`release_check.py`、`portability_check.py`、`wheel_check.py`、`check_docs.py`、`check_config.py`、`bench_memory_search.py` |
| `examples/`、`systems/` | 示例智能体系统（含 `config.yaml`、skills、eval）；用户/已发布系统 |
| `deploy/` | systemd unit 和 slice、Caddyfile、路由、可选 BBR ingress |
| `docker/` | 沙箱镜像（`agent/Dockerfile`）和浏览器机器镜像 |
| `policies/`、`ACTION_POLICY.md` | 操作策略（audit/block） |
| `evals/` | 聊天搜索评估与自我改进评估（`evals/search`、`evals/self_improvement`） |
| `tests/` | pytest 测试、JS 测试（`.test.mjs`、`.test.cjs`、`tests/js/`） |
| `releases/manifest.json`、`src/grid/core/__init__.py` | 机器可读发布 manifest 与 `__version__` |
| `core/`、`utils/`、`tools/`、`schemas/`、`web_chat/`、`grid_control/`、`timeline/`、`context_inspector/`、`grid_node/`、`agent_chat.py`、`grid.py`、`grid_mcp.py` | checkout 中的薄兼容垫片；见[仓库布局与迁移边界](#layout) |
| `CHANGELOG.md`、`AGENTS.md`、`CODEX_WORKERS.md`、`CLAUDE.md` | 变更历史和智能体指令（文档修改时不要移除） |

关键入口：`apps/web_chat/__main__.py`（服务器参数和模式）、`apps/web_chat/accounts/cli.py`（运维命令）、`src/grid/core/factory/turns.py`（外部操作前的修订 gate）、`src/grid/core/revisions.py`（合约与修订 manifest）、`src/grid/core/conversation/conversation_store.py`（聊天存储）、`src/grid/core/crypto/`（GRC2、迁移、PQ 备份）、`src/grid/utils/process_limits.py`（cgroup）、`apps/web_chat/files/download_origin.py` 与 `deploy/bbr-ingress/`（可选 BBR）。

## <a id="layout"></a>仓库布局与迁移边界

- 库代码位于 `src/grid/`：`core/`、`tools/`、`utils/`、`schemas/`；应用位于 `apps/web_chat/`、`apps/cli/`（`agent_chat.py`、`grid.py`、`grid_mcp.py`、`grid_control/`、`timeline/`、`context_inspector/`）和 `apps/node/`（`grid_node/`、`grid_node_go/`）。没有副本或符号链接：每个实现只有一个物理文件。
- 根目录包（`core/`、`utils/`、`tools/`、`schemas/`、`web_chat/`、`grid_control/`、`timeline/`、`context_inspector/`、`grid_node/`）和根模块 `agent_chat.py`、`grid.py`、`grid_mcp.py` 是 checkout 中的薄兼容垫片，把导入、`python -m ...` 模块调用和直接运行脚本重定向到新路径；`tools/release_check.py` 和 `tools/portability_check.py` 是 `scripts/` 的薄包装。wheel 不包含这些垫片和包装：`pyproject.toml` 将 `src/grid` 和 `apps/...` 映射回历史顶层模块名（`core`、`tools`、`utils`、`schemas`、`web_chat`、`grid_node`、CLI 模块），因此安装后的导入和控制台命令保持不变（`agent-chat`、`grid`、`grid-web-chat`、`grid-timeline`、`grid-control`、`grid-workshop`）。
- `src/grid/core/paths.py` 在 checkout 与已安装 wheel 下解析项目根、库根和应用路径，兼容 `__file__` 和 Windows。`resolve_tools_directory` 只会在 checkout 中把相对模式 `../../tools/...` 重写到 `src/grid/tools/...`；用户自己的 `./tools` 目录保持不变。
- Docker 与 Go：`docker/browser-machine/Dockerfile` 复制 `apps/node/grid_node`，其 `.dockerignore` 允许该路径，`apps/node/grid_node_go/build.sh` 把二进制输出到 `dist/grid-node`。服务器在 `dist/grid-node`、`apps/node/grid_node/bin`（checkout）和 `grid_node/bin`（wheel）或 `GRID_NODE_BIN_DIR` 中查找节点二进制。
- 迁移边界：根垫片是为旧导入和旧路径有意保留的；不要把新代码放进根垫片——库代码放 `src/grid/`，应用放 `apps/`。不要依赖符号链接（Windows 和 wheel 不会保留）。wheel 不包含根包装和 `scripts/`；由 `python scripts/wheel_check.py` 检查。

## 测试与检查

本地：

```bash
pytest -q
node --test tests/*.test.mjs tests/*.test.cjs tests/js/*.test.mjs
ruff check . --select E9,F63,F7,F82 --output-format github
python scripts/portability_check.py
python scripts/release_check.py --json
python scripts/check_docs.py
```

与 CI 相同的完整运行（报告所有失败、严格 marker、超时）：

```bash
python -m pytest -o addopts="" -ra --strict-markers --timeout=300
```

定向集合：

```bash
python -m pytest -q tests/test_revision_compatibility.py tests/test_context_migration.py
python -m pytest -q tests/test_memory_core.py tests/test_config.py
node --test tests/web_chat_reference.test.mjs
deploy/bbr-ingress/tests/early-refusal.sh
deploy/bbr-ingress/tests/download-origin.sh
node --experimental-default-type=module --test tests/bbr_download_client.test.mjs
python evals/search/run_eval.py --validate-only
```

检查边界：

- CI 的 `ruff` 只检查会在运行时报错的类别（`E9,F63,F7,F82`），不检查风格；
- CI 的 pytest 在 Python 3.11 和 3.12 上运行；`portable` 任务在 Ubuntu/macOS/Windows 上故意隐藏外部程序（无 bd、Docker、Node、Git），通过 `scripts/portability_check.py` 和定向的 tracker/backend/portability 测试验证；
- JS 测试使用 Node 22，包括 `tests/js/`；
- CI 会构建镜像；对 `grid-agent` 检查以 `agent` 身份运行、`rg` 和 `git` 在 `/workspace` 中可用且无 capabilities；
- `scripts/release_check.py` 离线且无依赖，因此 CI 在安装包之前运行它；
- `early-refusal.sh` 和 `download-origin.sh` 无需 root/线上 nginx 即可安全运行；`live-auth.sh` 需要线上安装参数，且只发送匿名只读请求；真实 Docker/Playwright/浏览器检查不在 CI 中——不要把未运行的检查说成已通过；
- 普通改动不进行 live 运行、生产重启、生产配置或密钥修改。

## CI/CD 与发布

`.github/workflows/ci.yml`（pull request、推送到 `feature/**`、`fix/**`、`refactor/**`、`workflow_dispatch`，并由 CD 调用）：

- `lint` —— 仅 ruff 错误；
- `release` —— 干净 checkout（`test ! -e .env`，`test ! -e config.yaml`），安装依赖前离线运行 `python scripts/release_check.py --json`，然后运行定向修订测试；
- `test` —— Python 3.11 和 3.12 上的 pytest；
- `portable` —— Ubuntu/macOS/Windows 无外部工具检查；
- `js` —— Node 22 UI 测试；
- `images` —— 构建 `grid-agent-system`（`.`）和 `grid-agent`（`docker/agent`）并检查沙箱工具。

`.github/workflows/cd.yml`（推送到 `main`/`master`、`v*` tag、`workflow_dispatch`）：先完整调用 CI，再构建包（`python -m build`）和推送到 GHCR 的镜像（`ghcr.io/<owner>/grid-agent-system`、`ghcr.io/<owner>/grid-agent`）。对于 tag `v1.2.3`，镜像 tag 为 `1.2.3`、`1.2`、`latest`、`sha-<commit>`；tag 需与 `releases/manifest.json`（`current`）和 `core.__version__` 一致；随后使用包和自动生成说明创建 GitHub Release。

发布步骤：

1. 更新 `src/grid/core/__init__.py` 和 `releases/manifest.json` 条目（版本、日期、变更、测试、修订合约）；让 `status`/`activation` 如实描述状态（0.2.0 为 `prepared`，尚未激活）。
2. `python scripts/release_check.py --json` —— `ok: true`、`failed: []`；检查 schema、无密钥、版本唯一、`current == core.__version__`、合约 digest、`permissions_authority=action_policy`、`legacy_conversations=read-only`、`repin=never`、无 replay/exactly-once 声明、列出的测试文件存在。
3. 运行完整检查，并使用不含生产 `.env` 的干净 checkout。
4. `git tag v1.2.3 && git push <remote> v1.2.3` —— CD 发布包、镜像和 release。只有所有者要求时才 push。
5. 服务器上的激活按 [maintenance.md](maintenance.md) 手动进行：备份 → 审阅 → 重启 → 验证。没有自动激活。

不可绕过的规则：不要为让发布通过而修改 digest/manifest；不一致是信号；不要把 `.env`、含密钥的 `config.yaml`、日志、数据库或密钥提交到 Git；验证新版本后停用旧的不安全构建。

## Evals

### 聊天搜索

`evals/search/` 是可复现的 RU/EN 评估（`corpus.jsonl`、`queries.jsonl`、`thresholds.json`、`RESULTS.md`）。Hybrid 默认使用确定性的概念 embedder（无需网络或模型）；评估检查用户隔离、分支、已删除聊天、工具噪声，并防止降低阈值。

```bash
python evals/search/run_eval.py --validate-only
python evals/search/run_eval.py --mode both
```

### 管理员自我改进

`evals/self_improvement/` 衡量管理员改进 Grid 的效果（结果、diff 质量、过程、成本）；没有 LLM 裁判，指标来自保存的运行事实。需要 Docker、`grid-agent-system:local` 和 `python:3.11-slim` 镜像，以及 `OPENROUTER_API_KEY`（来自环境或 `.env`）。

```bash
python -m evals.self_improvement.probe --reps 3
python -m evals.self_improvement.harness validate
python -m evals.self_improvement.harness run --runs 3
python -m evals.self_improvement.harness report ~/.grid/evals/<stamp>
```

结果保存在 `~/.grid/evals/<stamp>/<case>/<run>/`（`result.json`、`run.json`、`experiments.db`、日志、`scorecard.json`）。用例和指标细节见 `evals/self_improvement/README.md` 和 `RESULTS.md`。

## 变更边界

- 没有有意发布时不要修改修订合约和 digest：这会破坏已保存会话的兼容性。
- 隔离、策略和加密的修改需要对应测试并如实描述边界（容器不是对宿主机的完整沙箱；策略补充隔离）。
- 文档以三种语言维护：`docs/{en,ru,zh-CN}/{deployment,maintenance,development}.md`；组件 README 是链接到三种语言的简洁入口。
- 密钥、live 状态和生产数据不得进入测试或示例。
