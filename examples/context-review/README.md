# Context review

En: [Systems → Context review](../../docs/en/systems.md#context-review) · Ru: [Системы → Context review](../../docs/ru/systems.md#context-review) · 中文: [系统 → Context review](../../docs/zh-CN/systems.md#context-review)
Tools: [English](../../docs/en/tools.md#project-tools) · [Русский](../../docs/ru/tools.md#project-tools) · [简体中文](../../docs/zh-CN/tools.md#project-tools)

## Contents

- [What it is](#what-it-is)
- [Run](#run)
- [Layout](#layout)
- [Limits](#limits)

## What it is

A reviewer system for reported bad answers. The routed `reviewer` examines a workspace holding a frozen `case/` and `source/`, calls `read_recent_logs`, writes a triage report (`save_triage_report`) and proposes a concrete diff (`propose_change`), delegating implementation proposals to the `proposer` agent (`call_proposer`). Skills: `diagnosis`, `proposal`.

## Run

```bash
agent-chat --config examples/context-review/config.yaml --agent reviewer --path /path/to/review-case -m "Review the reported answer"
```

Prepare the workspace with `case/` (the complaint and answer) and `source/` (the relevant system/config snapshot). Model keys come from the catalog (`catalog/providers.yaml`; this config selects GLM/Grok via OpenRouter, so set `OPENROUTER_API_KEY`).

## Layout

`config.yaml` — agents, tools, models; `tools/review_tools.py` — `propose_change`, `save_triage_report`, `read_recent_logs` (read-only toward production); `skills/` — diagnosis and proposal protocols.

## Limits

Tailored to the case/source layout and log access; it only proposes changes and applies nothing; needs model provider keys; not a general chat system and not in the default router.
