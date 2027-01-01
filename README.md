# Grid

Grid runs AI agent systems. A system is a YAML config with agents, models, tools and prompts; Grid adds routing between systems, model fallback, a web chat and command-line interfaces. Conversations, workspaces, logs and traces live in a working directory you choose.

Documentation: [English](docs/en/README.md) · [Русский](docs/ru/README.md) · [简体中文](docs/zh-CN/README.md)

## Requirements and keys

- Python 3.11 or newer and Git.
- `OPENROUTER_API_KEY` — the shipped `routing.yaml` uses it for the router and policy decisions.
- `OPENCODE_API_KEY` — the default engineering agent's model (`deepseek-flash-latest`); `OPENCODE_RESERVE_API_KEY` is its backup key.
- Optional: `KIMI_CODE_API_KEY` for Kimi Code models, `OPENAI_API_KEY` for OpenAI models, a ChatGPT plan sign-in (`python -m web_chat.chatgpt login`) or a Claude Code CLI subscription (`claude auth login`, provider `auth: claude`).
- `GRID_SECRETS_KEY` — only for a multi-user (`--accounts`) server that stores users' own keys; make one with `python -m web_chat.vault new-key`.
- Docker — for container isolation and `--accounts` (each user's agents run in their own container); `rg` and `ffmpeg` are optional accelerators for search and voice.

Keys go into `.env` (copy `.env.example`), never into YAML configs or Git. See [Configuration](docs/en/configuration.md) for models, routing, fallback and limits.

## Quick start

```bash
git clone https://github.com/Daniil274/grid.git
cd grid
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
cp .env.example .env
# Set OPENROUTER_API_KEY and OPENCODE_API_KEY in .env
agent-chat --routing routing.yaml --path . -m "Say hello in one sentence."
```

Windows PowerShell: `py -3 -m venv .venv`, `.\.venv\Scripts\Activate.ps1`; details in the [quickstart](docs/en/quickstart.md).

## Repository layout

- `src/grid/` — the library: `core/` (agent runtime), `tools/`, `utils/`, `schemas/`.
- `apps/` — applications: `web_chat/`, `cli/` (`agent_chat.py`, `grid.py`, `grid_mcp.py`, `grid_control/`, `timeline/`, `context_inspector/`), `node/` (`grid_node/`, `grid_node_go/`).
- `scripts/` — offline checks and utilities (`release_check.py`, `portability_check.py`, `wheel_check.py`, `check_docs.py`); `examples/`, `systems/`, `docker/`, `deploy/`, `tests/`, `evals/` keep their roles.

Root `core/`, `utils/`, `tools/`, `schemas/`, `web_chat/`, `grid_control/`, `timeline/`, `context_inspector/`, `grid_node/` and `agent_chat.py`, `grid.py`, `grid_mcp.py` are thin compatibility shims kept for old imports and direct script runs; implementations live only under `src/grid/` and `apps/`. The wheel maps the new paths back to the historical module names, so imports and `agent-chat`, `grid`, `grid-web-chat`, `grid-timeline`, `grid-control` console scripts do not change. Details and migration limits are in [Development](docs/en/development.md#layout).

## Scenarios

| Goal | Command or path |
|---|---|
| One CLI answer with automatic routing | `agent-chat --routing routing.yaml --path . -m "..."` |
| One system without routing | `agent-chat --config examples/coder/config.yaml --path . -m "..."` |
| Interactive CLI session | `agent-chat --routing routing.yaml --path .` |
| Local browser chat, one user, no sign-in | `grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000` |
| Local Docker mode | `docker compose up --build` |
| Multi-user site with sign-in and per-user containers | Docker or systemd, then `grid-web-chat accounts --data-dir /data create-admin --username admin`; see [Deployment](docs/en/deployment.md) |
| Backups, upgrades, restart, optional BBR | [Maintenance](docs/en/maintenance.md) |
| Tests, lint, layout and releases | [Development](docs/en/development.md#layout) |

`--unsafe-single-user` makes every connection the local administrator; use it only on a machine nobody else can reach. Everything else — working directory and uploads, MCP and web search, Telegram and devices, systems, built-in tools — is covered in the [documentation index](docs/en/README.md).
