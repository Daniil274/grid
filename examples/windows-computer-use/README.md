# Windows computer use

En: [Systems → Windows computer use](../../docs/en/systems.md#windows-computer-use) · Ru: [Системы → Windows computer use](../../docs/ru/systems.md#windows-computer-use) · 中文: [系统 → Windows computer use](../../docs/zh-CN/systems.md#windows-computer-use)
Tools: [English](../../docs/en/tools.md#project-tools) · [Русский](../../docs/ru/tools.md#project-tools) · [简体中文](../../docs/zh-CN/tools.md#project-tools)

## Contents

- [What it is](#what-it-is)
- [Run](#run)
- [Tools](#tools)
- [Limits](#limits)

## What it is

Autonomous Windows desktop agent (`windows_operator`, `desktop` route) that perceives and controls applications on the user's machine. Perception is hybrid: the UI Automation tree is primary, an annotated screenshot is the visual fallback. One model turn can carry several actions plus a final `perceive()` because `parallel_tool_calls` is enabled.

## Run

```bash
pip install -r examples/windows-computer-use/requirements.txt
python agent_chat.py --config examples/windows-computer-use/config.yaml --agent windows_operator
```

Set `--path` or `settings.working_directory` to choose the workspace (default `./workspace` holds `scratchpad.md` and `screenshots/`). Tools declare `TOOL_REQUIREMENTS` (Windows, PowerShell, Python modules) so health checks explain missing pieces before a bare import error.

## Tools

`perceive` — UIA element tree plus annotated screenshot saved under `screenshots/`; `click` — by UIA element name with x,y fallback; `type_into` — Unicode/Cyrillic-safe text input; `hotkey`, `scroll`, `drag`; `list_windows`, `focus_window`, `active_window`; `scratchpad_write`, `scratchpad_read`, `scratchpad_append` for file-based session memory across context compaction. Nothing else shows the screen: call `perceive` last in the response that needs the result.

## Limits

Windows only, interactive desktop session (not headless). Requires `PyAutoGUI`, `Pillow`, `pywin32`; UIA is read through PowerShell's .NET `UIAutomationClient`. Operates the real desktop: use the action policy and avoid unattended destructive actions. `pyautogui.FAILSAFE` is disabled in the tools, so stopping must come from the agent loop or UI. One agent only.
