# 部署

[English](../en/deployment.md) · [Русский](../ru/deployment.md) · [简体中文](../zh-CN/deployment.md) · [目录](README.md)

Grid 的部署：本地安装、容器、HTTPS 代理后的多用户站点、密钥与隔离边界。维护与升级见 [maintenance.md](maintenance.md)，开发与测试见 [development.md](development.md)。

## 要求

- Python 3.11 或更新版本，Git；
- 至少一个模型提供商的 API 密钥；
- Docker —— 用于容器部署和 `--accounts` 模式：每个用户的智能体运行在该用户自己的容器中；
- ripgrep（`rg`）—— 用于文件搜索（`grep_tool`）；
- FFmpeg —— 用于 Telegram 语音频道和媒体处理；
- Node.js 22 —— 仅在开发时运行界面测试需要。

## 本地安装

```bash
git clone https://github.com/Daniil274/grid.git
cd grid
python -m venv .venv
. .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
```

开发与测试安装：`python -m pip install -e ".[dev]"`。可选依赖组：`.[node]`（Playwright）、`.[voice]`（语音识别）、`.[search]`（numpy，用于 dense 搜索）。

从示例创建 `.env`：

```bash
cp .env.example .env          # Windows PowerShell: Copy-Item .env.example .env
```

在其中填写提供商密钥。智能体系统位于 `examples/<系统>/config.yaml`；`routing.yaml` 列出路由器可选择的系统和共享设置；`config.yaml.example` 是参数参考。不要把密钥写入 `config.yaml`、镜像或 Git。

启动：

```bash
# 多用户站点（必须登录）
grid-web-chat --accounts --data-dir ~/.grid/web --routing routing.yaml \
  --allowed-origin https://chat.example.com --host 127.0.0.1 --port 8000

# 单个本地用户，无需登录（仅限 loopback！）
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000

# 不通过路由目录，直接运行单个系统
grid-web-chat --unsafe-single-user --config examples/coder/config.yaml --host 127.0.0.1 --port 8000
```

服务器必须显式选择模式（`--accounts` 或 `--unsafe-single-user`）才会启动。`--unsafe-single-user` 会让每个连接都成为本地管理员，仅适用于没有其他人访问的机器。需要让其他人访问时使用 `--accounts`。

默认路径：

- 多用户服务器数据：`--data-dir`（默认 `~/.grid/web`）：`accounts.db`、`users/<id>/`、`reviews/`、`shares/`、`systems/`、`devices/`、`lazy.db`、`telegram.db`、`usage.db`、`perf_history.sqlite`、`server_restart.json`；
- 运维配置：`GRID_CONFIG_DIR`（默认 `~/.grid/config`）；首次启动时会把随附目录和系统配置复制到此处；
- 工作目录：`--path`；使用 `--accounts` 时为用户空间（位于 `--data-dir` 内）；
- 日志：系统日志目录（`--accounts` 时位于空间/数据目录内）、`action_policy.log`、回合日志。

## Docker

`Dockerfile` 镜像包含 Grid、Web 界面、Git、FFmpeg 和 DejaVu 字体。不需要挂载源码；`.dockerignore` 会排除 `.env`、日志、追踪和本地数据库。

```bash
docker build -t grid-agent-system .
```

镜像默认启动**安全的账户模式**：

```bash
docker run --rm -it \
  --env-file .env \
  -p 127.0.0.1:8000:8000 \
  -v /srv/grid/data:/data \
  grid-agent-system
```

- `--accounts --data-dir /data`：必须登录，不存在隐式管理员。
- 服务器以 uid 1000（`grid`）运行；挂载的卷必须对其可写：`mkdir -p /srv/grid/data && sudo chown 1000:1000 /srv/grid/data`。
- 智能体需要 Docker 后端：没有可用守护进程时服务器**不会启动**（fail closed）。镜像本身从不挂载 Docker socket。可选方案：挂载 `/var/run/docker.sock`（加入 docker 组等同于宿主机 root）、运行独立守护进程（DinD），或对所有用户完全信任时使用 `--trusted-users` 而不启动容器。
- 用户的智能体在沙箱镜像 `grid-agent:latest`（`isolation.image`）中运行：在宿主机上构建一次，使同一个 Docker 守护进程能看到它：`docker build -t grid-agent:latest docker/agent`（在代码检出目录执行）。
- 第一个管理员：`docker run --rm -it -v /srv/grid/data:/data grid-agent-system accounts --data-dir /data create-admin --username admin`（密码在控制台输入；`--data-dir` 是 `accounts` 的参数，必须写在子命令之前）。
- `-p 127.0.0.1:8000:8000` 只发布到 loopback；有账户模式下可以发布到更广范围，但前面仍必须放在 HTTPS 代理之后。

### Compose：本地模式

`docker-compose.yml` 是显式的单用户本地模式：`grid-web-chat --unsafe-single-user --routing /app/routing.yaml --path /workspace`，端口只发布在 `127.0.0.1:8000`。

```bash
docker compose up --build
# 从远程机器访问时使用隧道：ssh -L 8000:127.0.0.1:8000 user@server
```

工作目录为 `GRID_WORKSPACE`（默认当前目录），挂载到 `/workspace`。在 Linux root 下：`mkdir -p /srv/grid/workspace && chown 1000:1000 /srv/grid/workspace`，然后 `GRID_WORKSPACE=/srv/grid/workspace docker compose up --build`。

不要在 `--unsafe-single-user` 前面放公网代理：HTTPS 不会增加身份验证。

`evolution` 配置（`docker compose --profile evolution up workshop`）启动自我改进工作坊；`grid-control serve` 控制器需要在宿主机运行（见下文及 [maintenance.md](maintenance.md)）。

## 多用户站点

### systemd

`deploy/grid-web-chat.service` 假设代码位于 `/opt/grid`（含 `.venv`），状态位于 `/var/lib/grid-web`。安装 slice 和 unit：

```bash
# 代码和虚拟环境放在 /opt/grid（服务用户需可读）
sudo git clone https://github.com/Daniil274/grid.git /opt/grid
sudo python3 -m venv /opt/grid/.venv
sudo /opt/grid/.venv/bin/python -m pip install /opt/grid
# 服务用户及其状态目录
sudo useradd --system --home-dir /var/lib/grid-web --shell /usr/sbin/nologin grid
sudo usermod -aG docker grid
sudo install -d -o grid -g grid /var/lib/grid-web /var/lib/grid-web/config
# unit、slice 以及用户容器的沙箱镜像
sudo install -m 644 deploy/grid-web-chat.service deploy/grid-server.slice deploy/grid-users.slice /etc/systemd/system/
docker build -t grid-agent:latest docker/agent
sudo systemctl daemon-reload
```

把密钥放入 `/var/lib/grid-web/.env`（属主 `grid`，权限 600；unit 通过 `EnvironmentFile=-/var/lib/grid-web/.env` 读取），并在启动前在 unit 与 Caddyfile 中设置站点名：

```bash
sudo systemctl enable --now grid-web-chat
systemctl status grid-web-chat --no-pager
```

slice 把所有容器放进同一个共享 cgroup（`GRID_CGROUP_PARENT=grid-users.slice`），并给服务器独立的 CPU 权重（`Slice=grid-server.slice`）。`grid-users.slice` 限制所有容器合计的 CPU/内存/进程数；请按机器规模调整。Docker 需要 systemd cgroup 驱动（`docker info --format '{{.CgroupDriver}}'`）；若为 `cgroupfs`，请在 `GRID_CGROUP_PARENT` 中设置对应 cgroup 路径并另行配置限制。

unit 运行：

```bash
grid-web-chat --accounts --routing deploy/routing.yaml \
  --data-dir /var/lib/grid-web \
  --allowed-origin https://chat.example.com \
  --host 127.0.0.1 --port 8000 --secure-cookies
```

环境变量：`GRID_CONFIG_DIR=/var/lib/grid-web/config`、`EnvironmentFile=-/var/lib/grid-web/.env`、`GRID_CGROUP_PARENT=grid-users.slice`。服务器以 `grid` 用户运行，需要访问 Docker（unit 加入 `docker` 组；这等同于 root —— 请部署在专用主机或虚拟机上）。

### HTTPS 代理

`deploy/Caddyfile` 为 `chat.example.com` 提供自动证书、websocket 并原样传递 Host 头；服务器只监听 `127.0.0.1:8000`。

- 站点域名必须同时出现在 Caddyfile 和 unit 的 `--allowed-origin` 中。代理转发但服务器未列出的域名会在页面、登录和 websocket 之前返回 400。更改域名时同时修改两个文件。
- 位于另一台机器的代理必须加入 `--forwarded-allow-ips`；默认只信任 `127.0.0.1`。这样真实客户端地址才能到达登录频率限制，cookie 也会被标记为 `Secure`（配合 `--secure-cookies`）。
- Caddyfile 对文件和上传路径关闭压缩：压缩会破坏可续传下载和 `206 Partial Content`。
- 可通过 `--trusted-host` 添加额外主机名。loopback 名称和 `--host` 地址始终被接受。
- Caddy 安装示例：`sudo cp deploy/Caddyfile /etc/caddy/Caddyfile`（替换域名），`sudo systemctl reload caddy`。

### 用户、邀请与方案

只允许通过邀请注册。这些命令使用与服务器相同的 `--data-dir`，服务器运行时也可执行：

```bash
grid-web-chat accounts create-admin --username admin      # 密码在控制台输入
grid-web-chat accounts invite --days 7 --note "name"      # 生成 /login#invite=... 的代码
grid-web-chat accounts invite --tier friend --role user
grid-web-chat accounts list
grid-web-chat accounts set-tier --username NAME --tier TIER
grid-web-chat accounts import-chats --username admin --routing routing.yaml --path .
```

执行带 `--data-dir` 的命令时请传入与服务器相同的值，并写在子命令之前：`grid-web-chat accounts --data-dir /var/lib/grid-web create-admin --username admin`。`import-chats` 会把原单用户服务器的聊天和 SDK 会话复制到用户空间，不修改源文件，也不会向非空空间写入。

方案（`routing.yaml` 中的 `tiers`、`pools`、`pricing`）决定用谁的密钥付费、可用模型以及 `usd_per_turn`/`usd_per_day`/`usd_per_month` 限额；`user_limits` 限制并发回合数、每日（UTC）回合数和 token 数以及单回合 token 数。用户自己的密钥用 `GRID_SECRETS_KEY` 加密后存放在 `accounts.db`，从不返回界面。未设置 `GRID_SECRETS_KEY` 时密钥库关闭，服务器仍可运行。

### 网络与隔离

在 `--accounts` 模式下，每个用户的智能体都在其容器中运行，与 `isolation.enabled` 无关。单容器限制：`isolation.memory`（默认 `2g`）、`isolation.cpus`（`2`）、`isolation.pids_limit`（`512`）；共享限制由 `deploy/` 中的 slice 提供。每个用户有独立的 bridge 网络（`grid.network.tenant`，`enable_icc=false`）。这只是用户之间的隔离，**不是**对宿主机的完整沙箱：Docker 网关、宿主机发布端口和 `169.254.169.254`（云元数据）都可以从容器访问。请用宿主机防火墙规则或带 egress 代理的 `internal` 网络封闭这些路径。

代理变量（`HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 及小写形式）会传入容器；loopback 地址会改写为 `host.docker.internal`，因此代理必须监听网关地址或 `0.0.0.0`。

## 环境变量与密钥

| 变量 | 用途 |
|---|---|
| `OPENCODE_API_KEY`、`OPENROUTER_API_KEY`、`KIMI_CODE_API_KEY`、`OPENAI_API_KEY` | `.env.example` 中的模型提供商密钥 |
| `GRID_SECRETS_KEY` | 用户密钥和存储的加密密钥；`python -m web_chat.vault new-key`；多个密钥用逗号分隔以支持轮换（第一个用于加密，旧密钥仍可读取） |
| `GRID_CONFIG_DIR` | 运维配置目录（默认 `~/.grid/config`） |
| `GRID_CGROUP_PARENT` | 容器共用的 cgroup（`grid-users.slice`） |
| `GRID_TIMELINE_DB` | timeline DB 路径（`grid-timeline`），默认 `.grid/timeline.db` |
| `GRID_DOWNLOAD_ORIGIN` | 可选下载源（仅 `https://`），默认关闭；见 [maintenance.md](maintenance.md) |
| `GRID_CONTROL_URL`、`GRID_CONTROL_TASK_TOKEN`、`GRID_CONTROL_TOKEN` | 与自我改进控制器的连接；task token 只开放 task 路由 |
| `GRID_TRACING_TYPE`、`GRID_TRACING_LEVEL`、`GRID_TRACING_FILE`、`GRID_TRACING_ENDPOINT` | 追踪（`console`、`file`、`http`、`disabled`） |
| `SEARXNG_URL`、`SEARXNG_MAX_CONCURRENCY` | 供 `web_search` 使用的 SearXNG |
| `GRID_TOOL_THREADS`、`GRID_TOOL_SLOTS_PER_USER` | 服务器工具线程池（默认 32）和每用户并发槽（4） |
| `GRID_ENCRYPTION_MODE`、`GRID_ENCRYPTION_REQUIRED`、`GRID_ENCRYPTION_LEGACY_READ`、`GRID_ENCRYPTION_KEYRING` | 受保护（GRC2）存储模式，见 [maintenance.md](maintenance.md) |

规则：`.env` 不提交、不打进镜像；密钥不写入 `config.yaml`；`.env` 会整体传给服务器，因此不要放入不必要的密钥。`GRID_SECRETS_KEY` 和单用户 `secrets.key` 必须与数据备份分开保存。

## 责任边界

- 操作策略（`ACTION_POLICY.md`、`policies/action-policy.yaml`）可运行于审计或阻断模式，但它补充而非替代容器、文件权限、防火墙和外部服务控制。
- `grid-control serve` 使用明文 HTTP，并在 `Authorization` 头中传递 token：请只监听 loopback，或置于 TLS/受保护传输之后。
- `/node/pair` 由带 TTL 的一次性代码保护；`/node/connect` 需要设备 bearer token。
- 会话撤销作用于新命令和活动连接（空闲检查每 30 秒一次）；已开始的回合不会自动取消。
- 重启、备份、升级和 BBR 见 [maintenance.md](maintenance.md)。
