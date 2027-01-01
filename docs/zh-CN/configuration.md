# 配置

[English](../en/configuration.md) · [Русский](../ru/configuration.md) · [简体中文](../zh-CN/configuration.md) · [目录](README.md)

## 文件与优先级

| 文件 | 作用 |
|---|---|
| `routing.yaml` | 自动路由目录：路由模型、系统及其描述、共享路由设置、动作策略、上下文压缩、语音、个人智能体、用户限制和套餐 |
| `catalog/providers.yaml` | 提供商端点、凭据来源（`api_key_env`、`api_keys`、`auth: chatgpt`）、超时、重试、用量模式 |
| `catalog/models.yaml` | 模型键：提供商、API 模型名、`max_tokens`、`context_window`、`temperature`、`request_timeout`，可选 `price` |
| `examples/<系统>/config.yaml` | 单个系统：`settings`、`models.use`、工具、智能体、提示词模板 |
| `.env` | 只放密钥；示例见 `.env.example` |
| `config.yaml.example` | 所有字段的参考，不是可用配置（含占位路径） |
| `deploy/routing.yaml` | 带账号共享服务器的目录，不包含会操作宿主机的系统 |
| `~/.grid/config/` | Web 服务器的实际配置覆盖层；`GRID_CONFIG_DIR` 可移动位置 |

Web 服务器首次启动时会把随附文件接管到 `~/.grid/config`。该层中的文件整体替换 checkout 中的副本；文件内的相对引用（`../../catalog/providers.yaml`、策略文件）仍按 checkout 中的位置解析。密钥先读 checkout 的 `.env`，再被 `~/.grid/.env` 覆盖。可用 `python -m core.user_config reset <文件>` 把文件还原为 checkout 默认值，`python -m core.user_config list` 查看已接管的文件。

## 密钥与提供商

在 `catalog/providers.yaml`（或系统配置的 `providers:` 块）中定义提供商：

```yaml
providers:
  openrouter:
    name: openrouter
    base_url: https://openrouter.ai/api/v1
    api_key_env: OPENROUTER_API_KEY
    timeout: 300
    max_retries: 3
```

`api_keys` 可以列多个密钥并按顺序尝试；`auth: chatgpt` 使用 ChatGPT 订阅登录而不是 API 密钥。密钥从 `api_key_env` 指定的环境变量读取；`.env.example` 列出了随附变量：

- `OPENROUTER_API_KEY` — 路由器、策略判定和目录中的大多数模型。
- `OPENCODE_API_KEY`、`OPENCODE_RESERVE_API_KEY` — OpenCode Go 模型，包括 `deepseek-flash-latest`。
- `KIMI_CODE_API_KEY` — Kimi Code 订阅模型（`kimi-k3.1-pro`）。
- `OPENAI_API_KEY`、`MOONSHOT_API_KEY` — 可选的示例和提供商配置。
- `GRID_SECRETS_KEY` — 加密用户保存的凭据；生成命令：`python -m web_chat.vault new-key`。
- 其他：`SEARXNG_URL`、`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`、追踪变量（`GRID_TRACING_*`、`GRID_TIMELINE_ENABLED`）。

不要把密钥提交到 Git 或写进 YAML。在 `--accounts` 服务器上，如果套餐允许，用户可以在界面中保存自己的提供商密钥；密钥用 `GRID_SECRETS_KEY` 加密，之后不会再显示。没有 `GRID_SECRETS_KEY` 时无法保存密钥。

### ChatGPT 订阅

`chatgpt` 提供商（`auth: chatgpt`）使用 ChatGPT Plus/Pro 订阅而不是 API 密钥。登录、检查和退出：

```bash
python -m web_chat.chatgpt login
python -m web_chat.chatgpt check
python -m web_chat.chatgpt logout
```

登录使用 loopback 回调（`http://127.0.0.1:PORT/auth/callback`），只有在本机通过 `127.0.0.1` 打开 Grid 时可用。远程服务器需要 OpenAI 对该应用的批准。这类模型使用 Responses API，不支持 `max_output_tokens`/`temperature`；上下文压缩需要 chat completions，因此要把 `compact.summary_model` 设为普通提供商的模型。

### Claude Code CLI 订阅

`claude` 提供商（`auth: claude`）通过官方 Claude Code CLI 使用 Claude 订阅，而不是 API 密钥。Grid 不保存 Claude 凭据：每次调用由 CLI 自己的登录授权，并在每个请求前检查。在宿主机安装 CLI 并运行 `claude auth login`；二进制为 `PATH` 中的 `claude`、`GRID_CLAUDE_BINARY` 或提供商块中的 `claude_binary`。CLI 环境中会移除所有 API 密钥和云提供商变量，并禁用 CLI 自带工具、MCP 服务器和宿主设置；组织托管的 Claude Code 设置无法这样关闭。桥接只支持文本、图像和 function tools。该登录属于机器操作者：此类模型仅对管理员和本地单用户服务器可用，普通账户不可用。参见 `src/grid/core/models/claude_model.py` 和 `src/grid/core/models/claude_cli.py`。

## 模型

在 `catalog/models.yaml` 中定义模型键：

```yaml
models:
  deepseek-flash-latest:
    name: deepseek-v4.1-flash
    provider: opencode
    temperature: 0.2
    max_tokens: 384000
    context_window: 1000000
```

系统通过 `models: use: [...]` 列出允许使用的模型键；模型的 `provider` 必须存在于提供商注册表。智能体选择单个键或有序链：

```yaml
agents:
  engineer:
    model: deepseek-flash-latest
  researcher:
    model: [kimi-k2.6, glm-latest, deepseek-flash-latest]
```

构建智能体时，无法完成认证的提供商对应的模型会被跳过。在带账号的服务器上，不在用户套餐内的模型也会被跳过。

## 路由

`routing.yaml` 指定路由模型和可供选择的系统：

```yaml
providers: {use: [openrouter]}
models: {use: [router, policy]}

routing:
  model: router          # 上面 models 中的键
  api: decisions         # decisions 模型端点
  default_system: engineering
  systems_dir: systems   # 再加上存储中已发布的系统
  systems:
    engineering:
      config: examples/coder/config.yaml
      description: >-
        在代码仓库中进行实际的软件工程...
    pipeline:
      config: examples/coordinator-pipeline/config.yaml
      description: >-
        需要规划和委派的大型多阶段项目...
```

路由器读取消息和候选描述，先选系统，再按系统内智能体的 `description` 选智能体。`routable: false` 的智能体不会被选中；系统的 `default_agent` 是回退选项。路由调用失败或返回未知选项时回退到默认系统/智能体。只有一个候选时不需要调用模型。可用 `admins_only: true` 把系统限制为管理员使用。

## Fallback

智能体的 `model` 可以是列表；Grid 将其包装成一个 `FallbackModel`，作用于每一次请求：

- 仅在技术故障或额度限制时切换：超时、连接中断、`408/409/425/429/500/502/503/504`、`RateLimitError`、API 的已类型化 `400/401/402/403/404`、订阅/配额耗尽提示、凭据错误，以及提供商拒绝图片/PDF 附件（去掉附件后重试）。
- 策略拒绝、用户拒绝动作、content/safety 拒绝、文本后端的“not allowed/not authorized”以及未知错误不会切换；链在这里停止并把错误返回。
- 请求、工具和用户上下文保持不变，只更换模型及其设置。已经开始的流不会重放。
- 因缺少凭据或套餐限制而排除的模型会在最终错误中以 `Not tried: ...` 列出。出现 `AllModelsFailedError` 后不会重试整条链。

## 限制

系统配置的 `settings:`（字段定义见 `src/grid/schemas/schemas.py`）：

- `max_history` — 历史中保留的消息数（默认 15，范围 1–1000）。
- `max_turns` — 单次运行中智能体的步数（默认 10；`0` 取消限制，最大 300）。智能体自己的 `max_turns` 覆盖它。
- `agent_timeout` — 智能体自身工作的秒数（默认 900；`0` 关闭，最大 7200）。智能体的 `timeout` 覆盖它；委派所占时间由被委派者自己的限制约束。
- `max_tool_output_tokens` — 返回给模型的工具输出上限。
- `compact:` — 上下文接近模型窗口时的自动压缩和 micro 压缩；`buffer_tokens`、摘要模型/输出限制和失败次数在目录或系统配置中设置。
- `isolation:` — 每用户容器限制：`enabled`、`image`、`memory`、`cpus`、`pids_limit`、`cgroup_parent`。

提供商级别：`timeout` 和 `max_retries`。模型级别：`request_timeout`、`max_tokens`、`context_window`。

在多用户服务器上（`apps/web_chat/billing/limits.py`，模式 `UserLimitsPolicy`），`user_limits:` 限制单个用户：

```yaml
user_limits:
  running_turns: 2          # 该用户所有聊天中同时运行的回合数
  turns_per_day: 200        # 每个 UTC 日的回合数；省略表示不限
  tokens_per_day: 2000000   # 每个 UTC 日的输入+输出 token 数
  max_tokens_per_turn: 50000
  usd_per_turn: 0.5         # 运营方支付的美元；自己的密钥和订阅不计入
  usd_per_day: 5
  usd_per_month: 60
  storage_mb: 5000
```

`tiers:` 和 `pools:` 定义套餐：由哪个密钥池付费、允许哪些模型（`models`，支持通配符）、允许哪些自有凭据（`own_credentials`，如 `openrouter`、`openai`、`opencode-go`、`chatgpt`）以及套餐限制。`default_tier` 用于没有指定套餐的用户。只有套餐列出对应提供商时，用户自己的密钥才优先于密钥池；用户没有密钥时不会退而使用运营方的密钥。费用在调用完成后才能确定，因此一个回合可能超出美元预算一次调用的量。

## 访问与登录

Web 服务器必须显式选择一种模式：

```bash
# 一个本地用户，不需要登录。仅限 loopback。
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000

# 用户登录；状态保存在 --data-dir（默认 ~/.grid/web）。
grid-web-chat --accounts --data-dir ~/.grid/web --routing deploy/routing.yaml --host 127.0.0.1 --port 8000
```

账号命令操作同一个 `--data-dir`，服务器运行时也可以执行：

```bash
grid-web-chat accounts create-admin --username admin
grid-web-chat accounts invite --role user --tier new --days 7
grid-web-chat accounts list
grid-web-chat accounts set-tier --username NAME --tier new
grid-web-chat accounts import-chats --username NAME
```

密码只在交互提示中输入，不作为参数传递。`--accounts` 模式下每个用户的智能体运行在各自的容器中；没有可用的 Docker 时服务器拒绝启动，除非指定 `--trusted-users`（此时所有用户都在本机运行）。

服务器只响应已知的 `Host` 名称：loopback 名称、`--host` 地址、所有 `--trusted-host` 以及所有 `--allowed-origin` 的主机名。放在 HTTPS 代理后面时添加 `--allowed-origin https://你的域名`，必要时再加 `--trusted-host 你的域名`；`--forwarded-allow-ips` 列出可信代理（默认 `127.0.0.1`）。

提供商认证与网站登录是两回事：环境变量密钥、用户保存的密钥或 ChatGPT 订阅登录，见上文。

## 常见错误

| 错误或现象 | 原因与处理 |
|---|---|
| `Choose who may use this server` | 没有指定模式；传入 `--unsafe-single-user` 或 `--accounts` |
| 通过代理或自定义域名时所有页面 HTTP 400 | Host 未被允许：添加 `--allowed-origin` 和 `--trusted-host` |
| `--accounts` 报 Docker 错误并退出 | Docker 守护进程不可用；启动它，或只在可信主机上使用 `--trusted-users` |
| `No module named ...` | 解释器不对或未安装；激活 `.venv` 后运行 `python -m pip install -e .` |
| 找不到 `config.yaml` | 根目录的 `config.yaml.example` 只是参考；使用 `--routing routing.yaml` 或 `--config examples/<系统>/config.yaml` |
| `401`/`403`、认证或配额错误 | `.env` 中缺少或填错密钥，密钥/订阅额度耗尽；允许时会尝试链中的下一个模型 |
| 模型被静默跳过 | 提供商没有可用凭据，或模型不在用户套餐内；错误会列出 `Not tried: ...` |
| `429`、超时、`5xx` | 技术故障；fallback 链继续，若只配置了一个模型则全部失败 |
| 修改 checkout 中的配置无效 | 文件已被接管到 `~/.grid/config`；在那里修改或用 `python -m core.user_config reset <文件>` 还原；检查 `GRID_CONFIG_DIR` |
| 在设置中保存的密钥不生效 | `.env` 缺少或写错 `GRID_SECRETS_KEY`；用 `python -m web_chat.vault new-key` 生成并重启服务器 |
| 端口被占用 | 换一个 `--port` |
| `grep_tool` 很慢 | 未安装可选的 `rg`（ripgrep），Grid 退回 Python 搜索 |

另见[快速开始](quickstart.md)和[部署](deployment.md)。
