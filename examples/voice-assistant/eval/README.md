# Voice evaluation corpus

En: [Voice assistant](../README.md) · [Systems → Voice assistant](../../../docs/en/systems.md#voice-assistant)

## Contents

- [What it is](#what-it-is)
- [Run](#run)
- [Layout](#layout)
- [Limits](#limits)

## What it is

Synthetic Russian utterances for regression testing of speech recognition, endpointing and `jev` floor-control decisions. It is an eval set, not training data.

## Run

```bash
# generate audio (default: free Fish Audio S2.1 endpoint via OpenRouter)
python examples/voice-assistant/eval/generate.py
# add five paid Grok voices for the floor_control anchors
python examples/voice-assistant/eval/generate.py --control-grok
# transcribe through a running voice server and compute WER/CER
python examples/voice-assistant/eval/evaluate_stt.py --url http://127.0.0.1:8765 --profile clean
```

`generate.py` takes `--limit N`, `--force` and `--dry-run`; it loads `OPENROUTER_API_KEY` from the repository `.env`, prints an upper-bound estimate before paid requests, retries temporary errors, validates content type and reuses existing valid files. `evaluate_stt.py` accepts repeatable `--profile` and `--engine`, `--limit` and `--timeout`, posts each file to `/api/voice/transcribe`, writes per-file hypotheses to `audio/stt-results.jsonl` and prints aggregate WER/CER by acoustic profile, utterance set and synthesis engine.

## Layout

- `utterances.jsonl` — 36 references in six balanced sets, including `floor_01..floor_06` anchors.
- `profiles.json` — reproducible acoustic stress profiles (`clean`, `fast`, `slow`, `quiet`, `noise_12db`, `room_echo`, `phone`) and their deterministic assignment; anchors receive every profile.
- `generate.py` — OpenRouter TTS download, WAV normalization and augmentation.
- `evaluate_stt.py` — STT request loop and WER/CER report.
- `audio/manifest.jsonl` — generated metadata and exact expected text (created by `generate.py`).

## Limits

Requires `ffmpeg` and `ffprobe`; generation needs `OPENROUTER_API_KEY`. `--control-grok` adds paid requests (`x-ai/grok-voice-tts-1.0`). Synthetic speech does not replace recordings from the real microphone: use it for repeatable comparisons, then validate finalists on real speakers and room echo.
