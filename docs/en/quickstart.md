# Quickstart

[English](../en/quickstart.md) · [Русский](../ru/quickstart.md) · [简体中文](../zh-CN/quickstart.md) · [Contents](README.md)

This route starts from a clean checkout and ends with a first model answer, first in the CLI and then in the browser. Commands were checked against `apps/cli/agent_chat.py`, `apps/web_chat/__main__.py` and `pyproject.toml`.

## Requirements

- Python 3.11 or newer (`pyproject.toml`, `requires-python`).
- Git.
- A key for each model provider you use: `OPENROUTER_API_KEY` for the router and policy decisions, `OPENCODE_API_KEY` for the default engineering agent. Other providers are listed in `.env.example`.
- Optional: `rg` (ripgrep) speeds up file search; without it `grep_tool` uses a slower Python search.
- Optional: Docker for container isolation and the `--accounts` web server; `ffmpeg` for video and voice features.

## Install from a clean checkout

Linux and macOS (POSIX shell):

```bash
git clone https://github.com/Daniil274/grid.git
cd grid
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
```

Windows PowerShell:

```powershell
git clone https://github.com/Daniil274/grid.git
cd grid
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
```

If PowerShell blocks the activation script, allow it for this session only: `Set-ExecutionPolicy -Scope Process RemoteSigned`.

For development add the test and lint dependencies:

```bash
python -m pip install -e ".[dev]"
```

Optional extras: `node` (browser driver for `grid_node`), `voice` (speech), `search` (faster dense chat search). Install them as `python -m pip install -e ".[node]"` and so on.

Check that the entry points work:

```bash
agent-chat --help
grid-web-chat --help
```

If the console scripts are not on `PATH`, use `python apps/cli/agent_chat.py --help` (the root `agent_chat.py` is a compatibility shim) and `python -m web_chat --help`.

## Keys

Copy the environment template and fill in the providers you use:

```bash
cp .env.example .env          # PowerShell: Copy-Item .env.example .env
```

In `.env` set at least:

- `OPENROUTER_API_KEY` — the shipped `routing.yaml` uses it for the router and policy validator through `catalog/providers.yaml`.
- `OPENCODE_API_KEY` — used by the engineering system's model `deepseek-flash-latest`.

Do not put keys in `config.yaml`, YAML configs or Git. The CLI reads the checkout `.env` and then `~/.grid/.env`, which overrides it. A user who signs in to an accounts server can also store a personal key in the interface, encrypted with `GRID_SECRETS_KEY`; see [Configuration](configuration.md).

## First answer in the CLI

Automatic routing reads `routing.yaml`, picks a system and an agent for each message, and starts in the catalog's default system (`engineering`):

```bash
agent-chat --routing routing.yaml --path . -m "Say hello in one sentence."
```

To run one system without routing, pass its config. The shipped examples are working systems; the root `config.yaml.example` is a reference of fields, not a ready config:

```bash
agent-chat --config examples/coder/config.yaml --path . -m "Say hello in one sentence."
```

Without `-m`, `agent-chat` starts an interactive session. `--path .` makes the current directory the agent's working directory.

## First answer in the browser

Start the single-user web interface on loopback:

```bash
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>. `--unsafe-single-user` means no sign-in: every connection acts as the local admin. Use it only on a machine not reachable by others. For several users use `--accounts` (sign-in and per-user containers); the server refuses to start without one of the two flags.

On the first web server start, shipped catalog and system files are copied into the live config layer `~/.grid/config` (`GRID_CONFIG_DIR` moves it). Files there replace the checkout copies for reading, and edits made in the interface are written there; the checkout stays the default. The `.env` beside the layer (`~/.grid/.env`) overrides the checkout `.env`.

## Just installed from Docker?

`docker compose up --build` builds the image and starts the single-user web chat on `127.0.0.1:8000`; put keys in `.env` first. See [Deployment](deployment.md) for the accounts server, HTTPS and systemd.

## Common startup errors

| Symptom | Fix |
|---|---|
| `ModuleNotFoundError` or a command not found | Activate the virtual environment and rerun `python -m pip install -e .` |
| `Choose who may use this server` | Pass `--unsafe-single-user` (local only) or `--accounts` |
| `--path sets the single user's workspace; with --accounts every user has their own.` | Remove `--path` when starting with `--accounts`; user spaces live under `--data-dir` |
| HTTP 400 for every page behind a proxy | Add `--allowed-origin https://your.site` and, if needed, `--trusted-host your.site` |
| `--accounts` refuses to start without Docker | Start Docker, or use `--trusted-users` only on a fully trusted machine |
| `config.yaml` not found | Use `--routing routing.yaml`, or `--config examples/<system>/config.yaml` |
| A model is skipped as unavailable | Its provider key is missing or the model is not in the user's plan; see [Configuration](configuration.md) |

More error cases, keys, models, routing, fallback and limits are in [Configuration](configuration.md).
