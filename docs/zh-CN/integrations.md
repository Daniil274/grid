# 集成

[English](../en/integrations.md) · [Русский](../ru/integrations.md) · [简体中文](../zh-CN/integrations.md) · [目录](README.md)

本章介绍 Grid 如何走出普通浏览器聊天：设备与浏览器机器、节点更新、Telegram、MCP 服务器、网页搜索与抓取，以及个人模型凭据。YAML 中的服务商与模型见[配置](configuration.md)；系统内的工具声明见[工具](tools.md)。

## 设备与浏览器机器

打开 `/devices`（或界面中的设备链接）。页面列出运行中的设备和已配对的计算机；标题说明：“Browsers and computers your agents work on. Watch them live and take control at any moment.”

### 服务器上的浏览器机器

浏览器机器是 `grid-browser-machine:local` 镜像的容器：虚拟显示器上的 Chromium 加一个 `grid-node`。机器可以访问互联网但不能互访；同一用户的机器使用配置槽位（每个槽位一个 Docker 卷），因此一台机器上的登录在下一台仍存在；并行的机器占用不同槽位。

- 只有指定数量时服务器才启动机器：`--browser-machines N`（或 `GRID_BROWSER_MACHINES=N`）。`0` 表示不启动。需要 Docker 和镜像：将 `docker/browser-machine` 构建为 `grid-browser-machine:local`。
- **Start a browser machine** 请求一台机器并在连接后返回设备（启动时限 90 秒）。单个用户最多运行 2 台机器；服务器总数由 `--browser-machines` 决定。无人调用或观看超过 `idle_seconds`（默认 10 分钟）的机器会被自动停止。
- 运行中的机器显示 **Watch** 和 **Stop**。其设备 id 以 `browser-` 开头。
- 预期结果：点击 **Start a browser machine** 后卡片出现在列表中，聊天的目标选择器显示该机器名称。

### 配对您的计算机

1. 在 `/devices` 点击 **Connect your computer**。页面显示有效期 10 分钟的一次性配对码，以及 Linux/macOS、Windows PowerShell、Windows cmd 的一行安装命令。在 10 分钟内在计算机上执行其中一行。
2. 该命令下载 `grid-node`，用配对码配对，并安装为后台运行的服务。它通过令牌主动连接服务器；不会在计算机上开放端口。页面也提供直接二进制链接：Linux x86-64/ARM64、Windows x86-64、Android ARM64。
3. 节点提供设备驱动：`fs`（文件读/写/编辑/glob/grep）、`shell`、`browser`（Chrome/Chromium/Edge，工具包括 `browser_navigate`、`browser_snapshot`、`browser_screenshot`、`browser_click`、`browser_type`、`browser_press`、`browser_scroll`、`browser_history`、`browser_tabs`、`browser_wait`）和 `tools`（工具包）。默认：工作目录 `~/GridWorkspace`，状态目录 `~/.grid-node`（令牌、浏览器配置）。参数：`--driver fs,shell,browser,tools`、`--workdir DIR`、`--headless`、`--browser PATH`、`--name NAME`。
4. `grid-node version` 打印构建版本；错误或过期的配对码会使配对失败，页面会要求新码。已配对计算机会保留在 **Paired devices**，直到 **Forget** 吊销令牌。

配对后的预期结果：计算机出现在设备列表中并显示平台，安装命令提示已配对并在后台运行。

### 在聊天中选择目标

输入框旁的目标标签说明聊天工具在哪里执行：**Cloud**（服务器工作区）或您的一台设备。打开它并选择设备，标签会显示设备名称。

- 在设备上，基础工具保留名称和参数但在设备上执行：`file_read`/`file_write`/`file_edit`/`file_glob`/`file_grep` 转为节点的文件调用，`bash_tool` 转为 `shell_exec`，工具包调用经过 `tool_exec`。
- 路径限制在所选设备文件夹内；越界路径会先经过动作策略请求您批准，然后节点才执行。
- 如果目标设备断开，工具返回设备错误，不会悄悄回退到服务器磁盘。切回 **Cloud** 或重新连接节点。

预期结果：目标设为您的笔记本时，“list files in ./notes” 显示笔记本的文件夹内容，不触碰服务器工作区。

### 实时视图与控制

对于带浏览器驱动的设备或浏览器机器，**Watch** 打开实时视图：显示设备屏幕的画布、状态 **Watching** 以及 **Take control** / **Give back to agents** 按钮。您观看时智能体继续工作。按 **Take control** 会把您的点击和输入发送到设备并暂停智能体，直到您归还控制。查看器向节点发送输入；会话权限会重新检查，登出、停用账户或会话过期会停止控制输入。

### 节点更新

当服务器提供更新的构建时，节点会替换自己的二进制。每次连接时服务器比较节点版本与它通过 `/node/bin/<target>` 提供的二进制及其版本文件（由 `apps/node/grid_node_go/build.sh` 生成）；如果服务器的更新，就发送一条带 URL 和 sha256 的更新消息。节点下载、校验校验和并替换自己。支持的目标：Linux amd64/ARM64、Android ARM64、Windows amd64。没有二进制、版本文件或服务器 URL 时不提供更新，设备继续工作。更新失败会记录日志，不会断开连接要求。

预期结果：过期的节点重新连接后，设备卡片显示更新后的版本。要控制提供的二进制，将 `GRID_NODE_BIN_DIR` 设为包含构建好的节点及版本文件的目录。

## Telegram

Telegram 渠道是一个机器人，把 Telegram 私聊变成普通的 Grid 对话。未配置机器人令牌时它处于关闭状态。

### 管理员设置

- 通过环境：设置 `GRID_TELEGRAM_BOT_TOKEN` 和 `GRID_TELEGRAM_ENABLED=1`。只有标志没有令牌是配置错误，渠道不会启动。
- 通过界面：以管理员登录，打开 **Configuration → Telegram**（或 `/telegram`）。把 @BotFather 的令牌粘贴到 **Bot** 并点击 **Save token**。令牌封装存储到服务器 vault（需要 `GRID_SECRETS_KEY`），之后不再显示，只留末尾。保存即启用渠道；**Remove** 关闭并删除已存令牌。环境令牌优先于已存令牌。
- 保存后无需重启服务器即可重载渠道。它通过 `httpx` 长轮询工作，没有 webhook。

### 用户关联与命令

1. 打开 `/telegram`。在 **Your Telegram link** 中点击 **Link Telegram**；页面显示 10 分钟有效的一次性代码和 **Open Telegram** 链接。
2. 把代码发给机器人的私聊（或打开链接）。代码只能使用一次；关联会为该聊天保存到您的账户。
3. 像平常一样发送消息：它会作为您 Grid 对话的普通回合运行。语音消息在语音引擎和 `ffmpeg` 可用时转写。长回答按段落拆分（每条消息约 4000 字符）。
4. 智能体需要审批时，机器人发送 **Approval needed: `<tool>`** 及 **Approve** / **Decline** 按钮。Web 聊天中也能看到同一审批；任意一处的回答都会结案。转发的按钮会被拒绝，因为它不属于该私聊。
5. 命令（时间为 UTC）：

```
/remind 10m stretch             10 分钟后提醒
/remind 2h call Anna            2 小时后
/remind 18:30 stand-up          下一个 18:30
/remind daily 09:00 plan        每天 09:00
/remind every 90m water         每 90 分钟
/reminders                      等待中的提醒及 id
/cancel <id>                    删除一条
/cancel all                     删除全部
/help                           在聊天中显示同一列表
/unlink                         将该聊天与 Grid 解除关联
```

在 `/telegram` 点击 **Unlink**（或在聊天中发 `/unlink`）会删除关联，该处不再收到提醒。

### 隐私与限制

- 只保存关联码的哈希，代码本身不保留。每个聊天每 15 分钟有 5 次关联码尝试。
- 只有私聊可以关联，且只听取关联它的 Telegram 用户；其他人和群组的消息在到达空间前被拒绝。一个聊天只关联一个用户。
- 机器人令牌用服务器 vault 密钥封装；数据库保存封装字节，Web 界面只显示提示。日志会隐藏带令牌的 URL。
- 超过 30 分钟的回合会被要求在安全点停止并保留已完成部分。
- 语音回复需显式开启：设置 `GRID_TELEGRAM_VOICE_REPLIES=1` 并配置 TTS 与 `ffmpeg`。
- 删除渠道令牌或解除关联不会删除 `telegram.db`；删除该文件会忘记所有关联。

### 故障排除

| 现象 | 原因与处理 |
|---|---|
| `GRID_TELEGRAM_ENABLED is set but GRID_TELEGRAM_BOT_TOKEN is empty` | 导出令牌、在界面保存或取消该标志 |
| 令牌卡片不可用 | 未设置 `GRID_SECRETS_KEY`；服务器无法保存凭据，请用环境变量 |
| 机器人不回复 | 查看服务器日志的 `Telegram long poll failed`；错误令牌会被 Telegram 返回 HTTP 401，日志不含令牌 |
| “This chat is not linked” | 在 `/telegram` 获取新代码；代码 10 分钟有效且一次性 |
| “Voice notes need ffmpeg” | 安装 `ffmpeg` 或发送文本 |
| “This server is closed for your account” | 账户已停用；渠道与 Web 聊天一样拒绝 |

## MCP 服务器

外部工具通过系统配置 `tools:` 中声明的 MCP 服务器连接。每项 `type: "mcp"`，并提供 `server_command`（stdio 服务器）或 `tool_package`（在智能体运行处启动的工具包）。

```yaml
tools:
  git:
    type: "mcp"
    server_command: ["npx", "@cyanheads/git-mcp-server", "/path/to/repo"]
    env_vars:
      MCP_LOG_LEVEL: "info"
    description: "Git 管理：clone、commit、branch、merge"
    prompt_addition: "使用 git 处理仓库工作。"
```

- 服务器首次使用时启动并保持运行；按工作目录、容器和执行目标（云端或 `device:<id>`）共享。启用容器隔离时它在智能体容器内运行，受到与智能体命令相同的限制。目标为设备时跟随该目标。
- `codegraph` 键是特殊的：它在进程内作为九个 `codegraph_*` 函数工具提供，即使旧配置写 `type: mcp` 也不会启动 MCP 子进程。
- `env_vars` 向服务器传递环境变量；`description` 和 `prompt_addition` 告诉模型何时使用。
- 启动失败的服务器在该回合显示为不可用工具；回合用其余工具继续。
- 预期结果：声明服务器的工具出现在智能体工具列表中，调用在轨迹中显示为 MCP 步骤。服务器错误返回其文本（`isError` 显示为工具失败）。

Grid 也可以作为外部客户端（如 Codex）的 worker MCP 服务器：

```bash
grid serve-mcp --config config.yaml --workdir . --provider opencode
```

它通过 STDIO 提供 `grid_get_system`、`grid_start_agent`、`grid_get_agents`、`grid_wait_agents` 和 `grid_interrupt_agent`，参数有 `--max-concurrency`、`--default-timeout` 和 `--max-timeout`。客户端先调用 `grid_get_system` 获取可用模型/工具/限制，启动 worker，继续其他工作，再等待完成；等待从不取消 worker。

## 网页搜索与抓取

内置的 `web_search` 和 `web_fetch` 只需要 Python 标准库和网络；不需要 SearXNG 或额外包。

- `web_search` 直接查询搜索引擎，返回类似 SearXNG 的形状（`results`、`unresponsive_engines`、`infoboxes`、`suggestions`）。引擎：`bing`、`duckduckgo`、`wikipedia`、`stackexchange`、`arxiv`。类别选择引擎：`general` 和 `news` 使用 Bing、DuckDuckGo、Wikipedia；`it` 加入 StackExchange；`science` 使用 arXiv 和 Wikipedia。被两个引擎找到的链接排名更高；按 URL 合并重复项。
- 引擎拒绝不等于“没找到”：没有引擎回答时工具返回 `❌ Search failed` 并列出引擎原因（CAPTCHA、HTTP 429、超时）。空结果列表表示引擎已回答且确实没找到。
- 可选加速：设置 `SEARXNG_URL` 让 SearXNG 成为首选，内置搜索作为后备；`GRID_SEARCH_BACKEND=native|searxng` 强制后端。失败的 SearXNG 会被跳过 60 秒。
- `web_fetch` 下载页面，重定向时重新校验，在连接前拒绝私有/回环地址（检查所有解析地址），并限制响应体大小。没有 `aiohttp` 时使用标准库路径；没有 `trafilatura` 时用 BeautifulSoup 或自带清理提取文本。PDF 文本需要 `pypdf`；缺失时报告 `Reading PDF needs pypdf`。
- 预期结果：`web_search` 使用 `it` 类别查询 `python asyncio timeout` 返回去重链接；`web_fetch` 公共 URL 返回清理后的文本。

## 个人密钥与 ChatGPT 订阅

在带账户的服务器上，**Keys & billing** 显示用户计划、用量和计划允许携带的凭据。服务器存储需要 `GRID_SECRETS_KEY`；没有它面板会说明服务器无法保存凭据。

- 支持的服务商预设：`kimi`（Kimi/Moonshot AI）、`kimi-code`（Kimi Code / Kimi Plus）、`openrouter`、`openai`、`opencode-go` 和 `chatgpt`（ChatGPT 订阅）。计划的 `own_credentials` 列表决定允许哪些；用户自己的凭据优先于运营者的密钥池。
- 在字段中填入密钥并连接。服务器保存前会向提供商端点验证（每分钟 10 次）；坏密钥被拒绝，有效但缺少配额/模型/计划的密钥会说明具体原因。保存的密钥不会返回，只显示提示（末尾字符）。Remove 删除它。
- `chatgpt` 通过 ChatGPT OAuth 登录。它消耗 ChatGPT Plus/Pro 额度，只在 Grid 运行在您自己的计算机并以 `127.0.0.1` 打开时可用；远程服务器需要 OpenAI 对该应用的批准。允许时，自己的密钥或订阅调用不计入运营者的美元限额。
- 预期结果：连接密钥后条目显示 `connected` 和提示；模型列表会过滤到计划和密钥可运行的模型。

## 验证清单

| 检查 | 预期结果 |
|---|---|
| 打开 `/devices` | 显示标题、**Start a browser machine** 和 **Connect your computer** |
| 点击 **Connect your computer** | 出现代码、三行安装命令和二进制链接；代码 10 分钟后过期 |
| 配对节点并打开目标选择器 | 出现计算机；选中后工具在它上面运行 |
| 在浏览器设备上点 **Watch** | 实时画布显示页面；**Take control** 暂停智能体直到 **Give back** |
| 管理员保存 Telegram 令牌 | 渠道无需重启服务器即启动；只保留令牌提示 |
| 关联 Telegram 并发送 `/help` | 机器人回复命令列表；`/unlink` 解除关联 |
| 声明 MCP 服务器并调用 | 其工具出现在工具列表；调用显示为 MCP 步骤 |
| 用 `web_search` 搜索主题 | 返回带链接的结果；拒绝时列出引擎原因 |
| 连接个人密钥 | 验证后保存并只显示提示；删除后消失 |
| 执行 `grid-node version` | 输出 `grid-node <version> (<os> <arch>)` |

## 故障排除

| 现象 | 原因与处理 |
|---|---|
| **Start a browser machine** 禁用或失败 | `--browser-machines` 为 0、Docker 不可用或缺少 `grid-browser-machine:local` 镜像；查看服务器提示 |
| 机器自行停止 | 空闲期间（默认 10 分钟）无人调用或观看；重新启动一台 |
| 配对码被拒绝 | 代码过期（10 分钟）或已使用；在 `/devices` 生成新码 |
| 设备已配对但离线 | 节点进程未运行或无法连接服务器；检查计算机上的服务日志 |
| 工具仍在改服务器文件 | 聊天目标仍是 **Cloud**；在目标选择器中选择设备 |
| 节点从不更新 | 服务器在 `dist/grid-node`、`apps/node/grid_node/bin`（checkout）或 `grid_node/bin`（wheel）（或 `GRID_NODE_BIN_DIR`）没有更新的二进制/版本文件，或平台不受支持 |
| Telegram 令牌保存失败 | 缺少 `GRID_SECRETS_KEY` 或令牌不像 BotFather 令牌 |
| Telegram 关联码被拒绝 | 代码错误/过期或尝试过多（每 15 分钟 5 次）；请求新码 |
| Telegram 回答被拆分 | 消息上限约 4000 字符并按段落拆分；属正常现象 |
| MCP 工具不可用 | 服务器启动失败；在服务器日志中查找服务器名称和命令 |
| `web_search` 显示 Search failed | 所有引擎拒绝（CAPTCHA、429、超时）；稍后重试或配置 `SEARXNG_URL` |
| ChatGPT 登录失败 | Grid 未以 `127.0.0.1` 打开（远程服务器需要 OpenAI 批准）或计划不含该模型 |
