# Grid documentation

[English](../en/README.md) · [Русский](../ru/README.md) · [简体中文](../zh-CN/README.md)

Grid is a runtime for AI agent systems: one YAML config describes agents, their models, tools and prompts; a routing catalog selects a system and an agent for each message; the web chat and CLI run them and keep conversations, workspaces, logs and traces.

## Start by task

| Task | Chapter |
|---|---|
| Clean checkout, Python/venv on Linux, macOS or Windows, keys, first answer | [Quickstart](quickstart.md) |
| Providers, keys, models, routing, fallback, limits, access and common errors | [Configuration](configuration.md) |
| Working directory, files, uploads, memory, task tracker and code index | [Workspace](workspace.md) |
| MCP servers, web search, Telegram and devices | [Integrations](integrations.md) |
| System config layout, example systems, personal and published systems | [Systems](systems.md) |
| Built-in, project and package tools, including tool permissions | [Tools](tools.md) |
| Docker image, systemd and Caddy, a server with accounts | [Deployment](deployment.md) |
| Logs, traces, backups, updates and restart | [Maintenance](maintenance.md) |
| Tests, lint, repository layout, migration boundaries and release process | [Development](development.md#layout) |

## Component entry points

Short READMEs beside the code, outside this guide:

| Component | README |
|---|---|
| Example systems | [coder](../../examples/coder/README.md), [context-review](../../examples/context-review/README.md), [system-admin](../../examples/system-admin/README.md), [system-builder](../../examples/system-builder/README.md), [video-editor](../../examples/video-editor/README.md), [voice-assistant](../../examples/voice-assistant/README.md) and its [eval](../../examples/voice-assistant/eval/README.md), [windows-computer-use](../../examples/windows-computer-use/README.md) |
| System store | [systems/README.md](../../systems/README.md) |
| Memory | [src/grid/core/memory/README.md](../../src/grid/core/memory/README.md) |
| BBR ingress | [deploy/bbr-ingress/README.md](../../deploy/bbr-ingress/README.md), [PILOT.md](../../deploy/bbr-ingress/PILOT.md) |
| Self-improvement evals | [evals/self_improvement/README.md](../../evals/self_improvement/README.md) |
