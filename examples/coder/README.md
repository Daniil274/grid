# Coder

En: [Systems → Coder](../../docs/en/systems.md#coder) · Ru: [Системы → Coder](../../docs/ru/systems.md#coder) · 中文: [系统 → Coder](../../docs/zh-CN/systems.md#coder)
Tools: [English](../../docs/en/tools.md#project-tools) · [Русский](../../docs/ru/tools.md#project-tools) · [简体中文](../../docs/zh-CN/tools.md#project-tools)

## Contents

- [What it is](#what-it-is)
- [Run](#run)
- [Layout](#layout)
- [Limits](#limits)

## What it is

The default engineering system (`engineering` in `routing.yaml`). One routed agent `engineer`, two subagents (`general_purpose`, `web_spider`), workspace-confined file/search/shell/web tools in `tools/`, built-in SQLite tracker (`.grid/tracker/tracker.sqlite3`), in-process CodeGraph (`.grid/codeindex.db`), persistent memory (`.grid/memory.sqlite`), project/lazy/device tools, and an action-policy add-on (`action-policy.yaml`).

## Run

```bash
# interactive single-agent CLI (omit -m)
agent-chat --config examples/coder/config.yaml --agent engineer --path /path/to/repo

# or through the web chat (explicit mode)
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000
```

Copy `.env.example` to `.env` and set `OPENCODE_API_KEY` (and `OPENROUTER_API_KEY` if you use those models). `SEARXNG_URL` is optional for `web_search`. Smoke-test project tools from this directory with `python test_tools.py`.

## Layout

`config.yaml` — models, tools, agents, policy hooks; runtime tools live in the repository's `tools/runtime` and `core/integrations` (web search and fetch), while `tools/` here keeps compatibility shims for old imports; `skills/` — protocols (`beads`, `codegraph`, `memory`, web research); `mcp_server.py` — an example MCP server; `action-policy.yaml` — system policy add-on.

## Limits

Python runtime tools are imported into the server process: only trusted, reviewed code belongs there. Tool use still passes the action policy via declared `TOOL_EFFECTS`. CodeGraph parses Python exactly and other languages approximately. `rg` is used when present, with a Python fallback. Requires provider keys for the selected models.
