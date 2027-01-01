# Voice assistant

En: [Systems → Voice assistant](../../docs/en/systems.md#voice-assistant) · Ru: [Системы → Voice assistant](../../docs/ru/systems.md#voice-assistant) · 中文: [系统 → Voice assistant](../../docs/zh-CN/systems.md#voice-assistant)

## Contents

- [What it is](#what-it-is)
- [Run](#run)
- [Layout](#layout)
- [Conversation flow](#conversation-flow)
- [Speech settings](#speech-settings)
- [Limits](#limits)

## What it is

Voice front end for the web chat: continuous microphone capture, local faster-whisper STT, OpenRouter TTS, model-based turn control (`voice.decision_model: jev`) and optional routing (`voice.auto_route`) between `assistant` (read/search only, `../coder/tools`) and `engineer` (edit/run). Recognized text and decision requests go to OpenRouter while a conversation is open.

## Run

```bash
# Windows: .venv\Scripts\python.exe -m web_chat --config examples/voice-assistant/config.yaml.example --path . --port 8000
python -m web_chat --config examples/voice-assistant/config.yaml.example --path . --port 8000
```

Open <http://127.0.0.1:8000>, click **Начать разговор** once to grant the microphone, then speak. Set `OPENROUTER_API_KEY` in the repository `.env` or environment. Install speech extras with `python -m pip install -e ".[voice]"`; for CUDA use a CUDA-enabled PyTorch and the CUDA/cuDNN runtime required by your faster-whisper/CTranslate2 version.

## Layout

`config.yaml.example` — models (`mercury`, `jev`), agents, `voice:` section, project tools from `../coder/tools`; `eval/` — Russian synthetic speech corpus, generator and WER/CER evaluator (see `eval/README.md`).

## Conversation flow

An acoustic detector segments speech; 750 ms silence is an ASR boundary, not a reply trigger. Whisper transcribes, then `/api/voice/decide` asks `jev` to choose `wait` (keep listening), `respond` (submit a turn; queue if busy), `interrupt` (cancel active work, optionally send a replacement) or `ignore` (background speech/acknowledgement; paused playback resumes). New speech pauses playback locally; stale decisions are discarded; a decision error keeps the text and shows an error. Spoken requests preserve a typed draft.

## Speech settings

STT defaults in the example: `large-v3-turbo`, CUDA `device_index: 0`, `int8_float16`, Russian, beam 5, with an `initial_prompt` of project terms. Use `device: cpu`, `compute_type: int8` for CPU-only. TTS `backend` supports `auto`, `silero` and `windows` (the example uses `openrouter` with `x-ai/grok-voice-tts-1.0`, voice `eve`, `pronunciations` overrides). Silero expects a trusted local PyTorch model (`speech-text/model.pt` by default); Windows voices are an offline fallback with process startup overhead. Models are lazy-loaded and status checks never download; restart after changing speech settings.

## Limits

Microphone access requires localhost or HTTPS; detector is adaptive energy thresholds with browser echo cancellation, not a neural VAD; ASR works on segments, not streaming tokens. Automated tests mock inference and do not measure microphone quality or latency. Voice routes target single-user servers (not `--accounts`) and `voice.enabled` is off in `routing.yaml`. `eval/` requires `ffmpeg`/`ffprobe` and, for generation, `OPENROUTER_API_KEY`.
