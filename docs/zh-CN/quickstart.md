# 快速开始

[English](../en/quickstart.md) · [Русский](../ru/quickstart.md) · [简体中文](../zh-CN/quickstart.md) · [目录](README.md)

本路径从干净的 checkout 开始，先通过 CLI、再通过浏览器得到第一个模型回答。命令已对照 `apps/cli/agent_chat.py`、`apps/web_chat/__main__.py` 和 `pyproject.toml` 核对。

## 环境要求

- Python 3.11 或更高版本（`pyproject.toml` 的 `requires-python`）。
- Git。
- 所用模型提供商的密钥：`OPENROUTER_API_KEY` 用于路由器和策略判定，`OPENCODE_API_KEY` 用于默认工程系统的模型。其余提供商见 `.env.example`。
- 可选：`rg`（ripgrep）可加快文件搜索；没有它时 `grep_tool` 使用较慢的 Python 搜索。
- 可选：Docker 用于容器隔离和 `--accounts` Web 服务器；`ffmpeg` 用于视频和语音功能。

## 从干净的 checkout 安装

Linux 和 macOS（POSIX shell）：

```bash
git clone https://github.com/Daniil274/grid.git
cd grid
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
```

Windows PowerShell：

```powershell
git clone https://github.com/Daniil274/grid.git
cd grid
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
```

如果 PowerShell 阻止激活脚本，只为当前会话放行：`Set-ExecutionPolicy -Scope Process RemoteSigned`。

开发时安装测试和 lint 依赖：

```bash
python -m pip install -e ".[dev]"
```

可选附加项：`node`（`grid_node` 的浏览器驱动）、`voice`（语音）、`search`（更快的 dense 聊天搜索）。安装方式相同：`python -m pip install -e ".[node]"` 等。

检查入口命令：

```bash
agent-chat --help
grid-web-chat --help
```

如果命令行脚本不在 `PATH` 中，使用 `python apps/cli/agent_chat.py --help`（根目录 `agent_chat.py` 是兼容垫片）和 `python -m web_chat --help`。

## 密钥

复制环境模板并填写要用的提供商：

```bash
cp .env.example .env          # PowerShell: Copy-Item .env.example .env
```

在 `.env` 中至少填写：

- `OPENROUTER_API_KEY` — 随附的 `routing.yaml` 通过 `catalog/providers.yaml` 用它调用路由器和策略校验器。
- `OPENCODE_API_KEY` — 工程系统的模型 `deepseek-flash-latest` 使用它。

不要把密钥写进 `config.yaml`、YAML 配置或 Git。CLI 先读取 checkout 的 `.env`，再读取并覆盖它的 `~/.grid/.env`。带账号服务器的登录用户还可以在界面中保存个人密钥，使用 `GRID_SECRETS_KEY` 加密，详见[配置](configuration.md)。

## 在 CLI 中得到第一个回答

自动路由读取 `routing.yaml`，为每条消息选择系统和智能体，并从目录的默认系统（`engineering`）开始：

```bash
agent-chat --routing routing.yaml --path . -m "用一句话打个招呼。"
```

要绕过路由只运行一个系统，传入它的配置。仓库中的示例都是可用系统；根目录的 `config.yaml.example` 只是字段参考，不是可直接运行的配置：

```bash
agent-chat --config examples/coder/config.yaml --path . -m "用一句话打个招呼。"
```

不带 `-m` 时 `agent-chat` 进入交互会话。`--path .` 把当前目录设为智能体的工作目录。

## 在浏览器中得到第一个回答

在 loopback 上启动单用户 Web 界面：

```bash
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000
```

打开 <http://127.0.0.1:8000>。`--unsafe-single-user` 不需要登录：任何连接都以本地管理员身份操作。只应在其他人无法访问的机器上使用。多用户使用 `--accounts`（需要登录，每个用户有独立容器）；两个参数都不给时服务器拒绝启动。

Web 服务器第一次启动时会把随附的目录和系统配置复制到工作配置层 `~/.grid/config`（可用 `GRID_CONFIG_DIR` 移动）。该层中的文件在读取时替换 checkout 中的同名文件，界面中的修改也写入这里；checkout 仍是默认值。配置层旁的 `~/.grid/.env` 会覆盖 checkout 的 `.env`。

## 通过 Docker 启动

`docker compose up --build` 构建镜像并在 `127.0.0.1:8000` 启动单用户 Web 聊天；请先把密钥放进 `.env`。带账号的服务器、HTTPS 和 systemd 见[部署](deployment.md)。

## 常见启动错误

| 现象 | 处理 |
|---|---|
| `ModuleNotFoundError` 或找不到命令 | 激活虚拟环境并重新运行 `python -m pip install -e .` |
| `Choose who may use this server` | 传入 `--unsafe-single-user`（仅本地）或 `--accounts` |
| `--path sets the single user's workspace; with --accounts every user has their own.` | 使用 `--accounts` 时去掉 `--path`；每个用户的空间位于 `--data-dir` 下 |
| 通过代理访问时所有页面返回 HTTP 400 | 添加 `--allowed-origin https://你的域名`，必要时再加 `--trusted-host 你的域名` |
| `--accounts` 因 Docker 无法启动 | 启动 Docker，或仅在完全可信的机器上使用 `--trusted-users` |
| 找不到 `config.yaml` | 使用 `--routing routing.yaml` 或 `--config examples/<系统>/config.yaml` |
| 模型被作为不可用而跳过 | 缺少该提供商的密钥，或模型不在用户套餐内；见[配置](configuration.md) |

更多错误情形、密钥、模型、路由、fallback 和限制见[配置](configuration.md)。
