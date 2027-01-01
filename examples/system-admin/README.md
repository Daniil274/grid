# System admin

En: [Systems → System admin](../../docs/en/systems.md#system-admin) · Ru: [Системы → System admin](../../docs/ru/systems.md#system-admin) · 中文: [系统 → System admin](../../docs/zh-CN/systems.md#system-admin)
Self-improvement: [English](../../docs/en/systems.md#automation) · [Русский](../../docs/ru/systems.md#automation) · [简体中文](../../docs/zh-CN/systems.md#automation)

## Contents

- [What it is](#what-it-is)
- [Run](#run)
- [Layout](#layout)
- [Limits](#limits)

## What it is

The Grid administrator that works inside an evolution workshop clone. `administrator` coordinates, `architect` designs new systems, `improver` fixes failing systems. It reads the system catalog and health checks (`grid_systems_catalog`, `grid_check_system`), edits files with full effects/checks, and runs the experiment protocol through `control_*` tools (`control_begin`, `control_trial`, `control_submit`, `control_status`, `control_tasks`, `control_take_task`, `control_diff`, `control_revert`). Skills: `diagnosis`, `editing`, `experiment`, `grid-system`.

## Run

First prepare the evolution repository and a workshop, then start it against the workshop path:

```bash
grid-control init --repo /srv/grid-evolution.git --from /srv/grid --ref main
grid-workshop init /workshop                      # needs GRID_CONTROL_URL / GRID_CONTROL_TOKEN
agent-chat --config examples/system-admin/config.yaml --agent administrator --path /workshop
```

The workshop container is defined in `docker-compose.yml` (`docker compose --profile evolution up workshop`, UI on `:8001`); the controller policy JSON names the runtime/verifier images (`runtime_image`, `verifier_image`). Intentionally absent from `routing.yaml`: it changes Grid and must not run against the live copy.

## Layout

`config.yaml` — administrator/architect/improver agents, compaction settings, models; `skills/` — the four protocols; tools are shared `control_*`, `grid_systems_tools`, file tools, `git_log`.

## Limits

Only works in a git repository marked `grid.workshop=true` with a reachable controller (`GRID_CONTROL_URL`, `GRID_CONTROL_TOKEN`). It has no git write/push tools and no access to the host routing file; commits, SHAs, publishing and promotion belong to the controller/operator. Candidate evaluation needs Docker images (`runtime_image`, `verifier_image`). Scenario/HTTP evaluation is evidence, not a proof of agent quality.
