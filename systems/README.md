# Created systems

En: [Systems → Created systems](../docs/en/systems.md#systems-store) · Ru: [Системы → Созданные системы](../docs/ru/systems.md#systems-store) · 中文: [系统 → 已创建系统](../docs/zh-CN/systems.md#systems-store)
Catalog: [English](../docs/en/systems.md#catalog) · [Русский](../docs/ru/systems.md#catalog) · [简体中文](../docs/zh-CN/systems.md#catalog)

## Contents

- [What it is](#what-it-is)
- [Layout](#layout)
- [How routing finds it](#how-routing-finds-it)
- [Limits](#limits)

## What it is

Shared systems created on the web chat's `/systems` page. Each system is one directory with its Grid config, a `system.yaml` manifest and its own `skills/`, plus optional tool packages and quality evidence. Personal systems built through the chat live outside the workspace in `users/<id>/built_systems/`.

## Layout

- `config.yaml` — the Grid config; relative paths inside it resolve from the system's directory.
- `system.yaml` — name, router description and status: `draft`, `published` or `archived`.
- `skills/` — skills used by the system's agents.
- optional `tools/<package>/` — tool package, or a single `tools/<name>.py`; `README.md` — short description of the system.
- `.quality/` — evaluation evidence, contract requirements and per-tool records (`contract-required.json`, `evaluation.json`, `tool-*.json`).

Example structure:

```text
systems/
  my-system/
    config.yaml
    system.yaml
    README.md
    skills/
    tools/
    .quality/
      contract-required.json
      evaluation.json
```

## How routing finds it

Catalogs name this directory in `routing.systems_dir`; the router offers published systems next to the ones listed in the catalog. Storage and lifecycle are implemented in `core/system_store.py`; the `/systems` page and system builder use `web_chat/system_hub.py`.

## Limits

Published systems are read-only to the builder. Activation and publication of enrolled systems require current quality evidence in `.quality/`. Check `git status` before editing a shared system; `.quality/` files are generated evidence, not hand-written config.
