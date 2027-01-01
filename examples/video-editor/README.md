# Video editor

En: [Systems → Video editor](../../docs/en/systems.md#video-editor) · Ru: [Системы → Video editor](../../docs/ru/systems.md#video-editor) · 中文: [系统 → Video editor](../../docs/zh-CN/systems.md#video-editor)
Tools: [English](../../docs/en/tools.md#catalog) · [Русский](../../docs/ru/tools.md#catalog) · [简体中文](../../docs/zh-CN/tools.md#catalog)

## Contents

- [What it is](#what-it-is)
- [Run](#run)
- [Layout](#layout)
- [Limits](#limits)

## What it is

The `video` route: a video-director workflow built on FFmpeg. `video_director` (default agent) coordinates three specialists through agent tools: `video_annotator` (probe, frames, scene detection, annotation template), `video_editor` (cutlists, previews, subtitles, renders, concatenation) and `video_qc` (quality review of rendered output). Tools live in `tools/` as project tools.

## Run

Requires `ffmpeg` and `ffprobe` on `PATH`. Models come from `catalog/providers.yaml` (set the matching provider keys in `.env`).

```bash
agent-chat --config examples/video-editor/config.yaml --agent video_director --path /path/to/footage -m "Build a cutlist for the interview"
# or through routing.yaml (route key: video)
```

## Layout

`config.yaml` — agents and tool declarations; `tools/video_info_tools.py` and `tools/video_edit_tools.py` — project tools; `skills/video_pipeline.md` — the working protocol; `requirements.txt` notes the external FFmpeg dependency.

## Limits

FFmpeg with `ffmpeg`/`ffprobe` is mandatory; project tools run in the server process; large footage costs time and disk and renders can be long; no live capture or network editing; outputs must be stored in the workspace. When adding this system to a routing catalog, set `requires: [ffmpeg]`.
