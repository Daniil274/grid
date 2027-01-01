# System builder

En: [Systems → System builder](../../docs/en/systems.md#system-builder) · Ru: [Системы → System builder](../../docs/ru/systems.md#system-builder) · 中文: [系统 → System builder](../../docs/zh-CN/systems.md#system-builder)
Tool packages: [English](../../docs/en/tools.md#tool-packages) · [Русский](../../docs/ru/tools.md#tool-packages) · [简体中文](../../docs/zh-CN/tools.md#tool-packages)

## Contents

- [What it is](#what-it-is)
- [Run](#run)
- [Layout](#layout)
- [Limits](#limits)

## What it is

The routed `builder` system lets users create new Grid systems on the web chat's `/systems` page. It asks about the intended operations and acceptance criteria, then creates a draft directory with `config.yaml`, `system.yaml` manifest, `README.md`, skills and prompts, optional Python tool packages with tests, and `quality.yaml` acceptance scenarios. Tools include `builder_catalog`, `builder_tool_set`, `builder_read`, `builder_check`, `builder_create`, `builder_write`, `builder_write_files`, `builder_delete`, `builder_describe`, `builder_test_tools`, `builder_evaluate`, `builder_fork`, `builder_compare`. Skills: `building`, `quality`.

## Run

Routed through `routing.yaml` (`builder` entry, visible on `/systems`):

```bash
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000
# then open http://127.0.0.1:8000/systems
```

Direct CLI for development (the store is resolved by the host; `builder_catalog` shows the actual path):

```bash
agent-chat --config examples/system-builder/config.yaml --agent builder --path . -m "Describe your system"
```

## Layout

`config.yaml` — builder agent with builder tools; `skills/building.md` — how a system is structured; `skills/quality.md` — the acceptance/quality contract. Created systems live in the shared store `systems/<key>/` or in the private store `users/<id>/built_systems/<key>/` with `.quality/<key>/` evidence.

## Limits

Private user systems cannot import server `project_tools` or change providers; new Python runs only as container tool packages with pinned requirements (network disabled for evaluation). `builder_test_tools` and `builder_evaluate` need Docker. Evaluation predicts scenario behaviour, not prose quality or external integrations. Activation/publication remains an owner/admin action; active systems are changed via `builder_fork`. Keep repair cycles bounded (up to three are advised in the skill).
