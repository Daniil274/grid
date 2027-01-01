"""Web chat voice API.

Thin, per-app service around :class:`core.speech_processor.SpeechProcessor`:

- STT (faster-whisper) and TTS (Silero) each run on a dedicated single-thread
  executor so native calls never block the event loop.
- One busy slot per engine (no unbounded backlog): a request while an engine
  is busy gets HTTP 429.
- The busy slot is released from the worker thread's ``finally`` block, so it
  stays held until the native call returns even if the awaiting asyncio task
  is cancelled.
- Temporary directories live entirely inside the worker thread and are
  cleaned up on success, error and cancellation.
- No models are loaded or downloaded at import/startup/status time; status
  uses :func:`importlib.util.find_spec` only (never imports torch or
  faster-whisper).
- Configuration is re-read from ``deployment.voice_config_dict()`` - the routing
  catalog when the chat routes across systems, else the system's config - on
  each request and
  deep-merged over defaults without mutating the defaults. Model/device
  changes of an already loaded model require a service restart.

Routes (registered via ``register_voice_routes(app, deployment)``):

- ``GET  /api/voice/status``
- ``POST /api/voice/transcribe``  — raw ``audio/wav`` body (not multipart),
  mono PCM16, 8–48 kHz, ≤ 60 s, ≤ 4 MiB → ``{"text", "elapsed_ms"}``.
- ``POST /api/voice/synthesize`` — ``{"text"}`` ≤ 4000 chars → WAV bytes,
  or MP3 bytes when a remote provider answered and no ``ffmpeg`` is there
  to transcode them; the browser plays both.
- ``POST /api/voice/warmup``     — ``{"tts": false}``, STT always, TTS
  optional, executed off the event loop.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import inspect
import logging
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
import httpx

from core.speech_processor import SpeechProcessor
from core.paths import project_root
from core import windows_speech

logger = logging.getLogger("grid.web_chat.voice")

# Корень checkout (или установленного пакета), а не физическое место web_chat/media.
ROOT_DIR = project_root(__file__)

DEFAULT_VOICE_CONFIG: Dict[str, Any] = {
    # Off unless the config turns it on (voice.enabled: true).
    "enabled": False,
    "stt": {
        "backend": "faster-whisper",
        "model_size": "small",
        "device": "cuda",
        "compute_type": "int8_float16",
        "language": "ru",
        "beam_size": 1,
    },
    "tts": {
        "backend": "silero",
        "model_path": "speech-text/model.pt",  # resolved against repo root
        "device": "cpu",
        "speaker": "xenia",
        "sample_rate": 24000,
    },
}

OPENROUTER_TTS_URL = "https://openrouter.ai/api/v1/audio/speech"
OPENAI_TTS_URL = "https://api.openai.com/v1/audio/speech"
OPENAI_STT_BASE_URL = "https://api.openai.com/v1"
OPENROUTER_STT_BASE_URL = "https://openrouter.ai/api/v1"
TEMPORARY_TTS_STATUSES = {429, 502, 503, 524, 529}

#: Provider/backend names that keep the local engine.
LOCAL_STT_BACKENDS = frozenset({"", "auto", "local", "none", "faster-whisper", "faster_whisper", "fasterwhisper"})
LOCAL_TTS_BACKENDS = frozenset({"", "auto", "local", "none", "silero", "windows"})

#: faster-whisper model sizes. A remote provider must never be sent one of
#: these as a model id (``small`` is the local default, not an OpenAI model).
LOCAL_WHISPER_MODELS = frozenset(
    {
        "tiny",
        "tiny.en",
        "base",
        "base.en",
        "small",
        "small.en",
        "medium",
        "medium.en",
        "large",
        "large-v1",
        "large-v2",
        "large-v3",
        "large-v3-turbo",
        "turbo",
        "distil-small.en",
        "distil-medium.en",
        "distil-large-v2",
        "distil-large-v3",
    }
)

#: Silero's default speaker. Kept so a legacy ``speaker: xenia`` never leaks
#: into a remote provider's ``voice`` (and never overrides ``voice: aidar``).
DEFAULT_LOCAL_TTS_VOICE = "xenia"

DEFAULT_REMOTE_STT_MODELS = {"openai": "whisper-1", "openrouter": "openai/whisper-large-v3"}
DEFAULT_REMOTE_TTS_MODELS = {"openai": "gpt-4o-mini-tts", "openrouter": "x-ai/grok-voice-tts-1.0"}
DEFAULT_REMOTE_TTS_VOICES = {"openai": "alloy", "openrouter": "eve"}
DEFAULT_REMOTE_STT_MODEL = "whisper-1"
DEFAULT_REMOTE_TTS_MODEL = "tts-1"
DEFAULT_REMOTE_TTS_VOICE = "alloy"

MAX_UPLOAD_SIZE = 4 * 1024 * 1024  # 4 MiB
MAX_AUDIO_DURATION_SEC = 60
MIN_SAMPLE_RATE = 8000
MAX_SAMPLE_RATE = 48000
MAX_TTS_TEXT_LENGTH = 4000

TRANSCRIBE_CONTENT_TYPES = {
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/vnd.wave",
    "application/octet-stream",
}

_STATUS_FIELDS = (
    "enabled",
    "stt_available",
    "tts_available",
    "stt_ready",
    "tts_ready",
    "issues",
    "stt_model",
    "stt_device",
    "tts_device",
)


class VoiceInputError(ValueError):
    """Invalid client input (bad WAV, wrong type, too large...)."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class VoiceBusyError(RuntimeError):
    """An engine is already processing a request (backlog is bounded to 1)."""


class VoiceDisabledError(RuntimeError):
    """Voice features are disabled in configuration."""


class VoiceUnavailableError(RuntimeError):
    """A dependency or model is missing (actionable message)."""


class VoiceForbiddenError(RuntimeError):
    """Служебное назначение tester не выдано для этой операции."""


class SynthesizeRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TTS_TEXT_LENGTH)


class WarmupRequest(BaseModel):
    tts: bool = False


def _module_available(name: str) -> bool:
    """Check importability without importing (no torch/faster_whisper import)."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge ``override`` over ``base`` into a new dict (no mutation)."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def validate_wav(wav_bytes: bytes) -> Dict[str, Any]:
    """Validate a raw WAV payload: RIFF header, PCM16 mono, sample rate,
    declared vs. actual samples and duration. Raises :class:`VoiceInputError`.

    Returns metadata (duration_sec, sample_rate, channels, bits_per_sample,
    data_size).
    """
    if len(wav_bytes) > MAX_UPLOAD_SIZE:
        raise VoiceInputError(
            f"Audio payload exceeds {MAX_UPLOAD_SIZE} bytes", status_code=413
        )
    if len(wav_bytes) < 12:
        raise VoiceInputError("WAV payload too short")
    if wav_bytes[:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE":
        raise VoiceInputError("Invalid WAV: expected RIFF/WAVE header")

    riff_size = struct.unpack_from("<I", wav_bytes, 4)[0]
    if riff_size + 8 != len(wav_bytes):
        raise VoiceInputError("Truncated WAV: RIFF size exceeds available bytes")

    fmt: Optional[tuple] = None
    data_size: Optional[int] = None
    data_offset: Optional[int] = None
    offset = 12
    while offset + 8 <= len(wav_bytes):
        chunk_id = wav_bytes[offset : offset + 4]
        chunk_size = struct.unpack_from("<I", wav_bytes, offset + 4)[0]
        chunk_data_start = offset + 8
        if chunk_data_start + chunk_size > len(wav_bytes):
            raise VoiceInputError(
                f"Truncated WAV: incomplete '{chunk_id.decode('ascii', 'replace').strip() or '?'}' chunk"
            )
        if chunk_id == b"fmt ":
            if chunk_size < 16:
                raise VoiceInputError("Invalid WAV: fmt chunk too small")
            (
                audio_format,
                channels,
                sample_rate,
                _byte_rate,
                block_align,
                bits_per_sample,
            ) = struct.unpack_from("<HHIIHH", wav_bytes, chunk_data_start)
            fmt = (audio_format, channels, sample_rate, block_align, bits_per_sample)
        elif chunk_id == b"data":
            data_size = chunk_size
            data_offset = chunk_data_start
        offset = chunk_data_start + chunk_size + (chunk_size & 1)  # word aligned

    if fmt is None:
        raise VoiceInputError("Invalid WAV: missing fmt chunk")
    if data_size is None or data_offset is None:
        raise VoiceInputError("Invalid WAV: missing data chunk")

    audio_format, channels, sample_rate, block_align, bits_per_sample = fmt
    if audio_format != 1:
        raise VoiceInputError(f"WAV must be PCM (format 1), got format {audio_format}")
    if channels != 1:
        raise VoiceInputError(f"WAV must be mono, got {channels} channels")
    if bits_per_sample != 16:
        raise VoiceInputError(f"WAV must be 16-bit PCM, got {bits_per_sample}-bit")
    if not MIN_SAMPLE_RATE <= sample_rate <= MAX_SAMPLE_RATE:
        raise VoiceInputError(
            f"WAV sample rate {sample_rate} out of range "
            f"{MIN_SAMPLE_RATE}..{MAX_SAMPLE_RATE} Hz"
        )
    if block_align != channels * (bits_per_sample // 8):
        raise VoiceInputError(f"Invalid WAV: block align {block_align} for mono PCM16")
    if data_size % block_align:
        raise VoiceInputError("Invalid WAV: incomplete PCM frame")

    actual_samples = len(wav_bytes) - data_offset
    if actual_samples < data_size:
        raise VoiceInputError(
            "Truncated WAV: fewer audio samples than the data chunk declares"
        )
    duration_sec = data_size / float(sample_rate * block_align)
    if data_size == 0 or duration_sec <= 0:
        raise VoiceInputError("WAV contains no audio samples")
    if duration_sec > MAX_AUDIO_DURATION_SEC:
        raise VoiceInputError(
            f"Audio duration {duration_sec:.1f}s exceeds limit of "
            f"{MAX_AUDIO_DURATION_SEC}s"
        )

    return {
        "duration_sec": duration_sec,
        "sample_rate": sample_rate,
        "channels": channels,
        "bits_per_sample": bits_per_sample,
        "data_size": data_size,
    }


def _silence_wav(duration_sec: float = 0.05, sample_rate: int = 16000) -> bytes:
    """Tiny valid mono PCM16 WAV used for STT warmup."""
    frames = max(1, int(sample_rate * duration_sec))
    data_size = frames * 2
    return b"".join(
        (
            b"RIFF",
            struct.pack("<I", 36 + data_size),
            b"WAVE",
            b"fmt ",
            struct.pack("<IHHIIHH", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16),
            b"data",
            struct.pack("<I", data_size),
            b"\x00" * data_size,
        )
    )


class VoiceService:
    """Per-application voice backend owning one core SpeechProcessor."""

    def __init__(self, deployment: Any) -> None:
        """*deployment* supplies the voice settings (web_chat.deployment)."""
        self._deployment = deployment
        self._processor = SpeechProcessor(self.voice_config())
        self._stt_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="grid-voice-stt"
        )
        self._tts_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="grid-voice-tts"
        )
        self._busy_guard = threading.Lock()
        self._stt_busy = False
        self._tts_busy = False
        self._stt_ready = False
        self._tts_ready = False
        self._closed = False

    # ── Configuration ─────────────────────────────────────────────────────

    @property
    def processor(self) -> SpeechProcessor:
        return self._processor

    def _config_parent(self) -> Path:
        try:
            config_path = Path(str(self._deployment.voice_source()[0] or ""))
        except Exception:
            config_path = Path()
        parent = config_path.parent if str(config_path) else Path()
        return parent if str(parent) else ROOT_DIR

    def voice_config(self) -> Dict[str, Any]:
        """Freshly read + merged voice config (defaults are never mutated)."""
        try:
            raw = self._deployment.voice_config_dict().get("voice") or {}
        except Exception:
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        config = _deep_merge(DEFAULT_VOICE_CONFIG, raw)

        tts_raw = raw.get("tts") if isinstance(raw.get("tts"), dict) else {}
        model_path = tts_raw.get("model_path")
        # For the local engine ``model`` and ``model_path`` name the same file:
        # ``model: speech-text/model.pt`` must not be mistaken for a remote id.
        local_model = str(tts_raw.get("model") or "").strip()
        if not model_path and local_model.lower().endswith((".pt", ".onnx")):
            model_path = local_model
        if model_path:
            path = Path(str(model_path))
            if not path.is_absolute():
                # Explicit relative paths resolve against the config file.
                path = self._config_parent() / path
            config["tts"]["model_path"] = str(path)
        else:
            # Default: repository-bundled Silero model.
            config["tts"]["model_path"] = str(ROOT_DIR / "speech-text" / "model.pt")
        return config

    def _refresh_processor_config(self) -> Dict[str, Any]:
        """Push the (possibly reloaded) config into the owned processor.

        Reloadable without restart: language, beam size, speaker, sample rate.
        Changing model/device of an already loaded model requires a restart.
        """
        config = self.voice_config()
        try:
            self._processor._config = config
        except Exception:  # pragma: no cover - mocked processors in tests
            pass
        return config

    # ── Status (no imports, no model loading) ─────────────────────────────

    # ── Provider / backend resolution ─────────────────────────────────────

    def _provider_entries(self) -> Dict[str, Any]:
        """Provider definitions: the config's ``providers`` section, then the registry.

        The registry (``catalog/providers.yaml`` plus the config) wins on a name
        clash; a provider declared only in this document still resolves.
        """
        entries: Dict[str, Any] = {}
        try:
            raw = self._deployment.voice_config_dict() or {}
            providers = raw.get("providers") if isinstance(raw, dict) else None
            if isinstance(providers, dict):
                entries.update(providers)
        except Exception:
            pass
        try:
            registry = self._deployment.model_registry()
            providers = getattr(registry, "providers", None)
            if isinstance(providers, dict) and providers:
                entries.update(providers)
        except Exception:
            pass
        return entries

    def _resolve_provider(self, provider_key: Any) -> Dict[str, Any]:
        """The definition of *provider_key* (base URL, key source, headers...)."""
        key = str(provider_key or "").strip()
        if not key:
            return {}
        entry = self._provider_entries().get(key)
        if entry is None:
            return {}
        if hasattr(entry, "model_dump"):
            try:
                entry = entry.model_dump()
            except Exception:
                entry = dict(vars(entry))
        resolved = dict(entry) if isinstance(entry, dict) else {}
        # A provider may list several keys (api_keys) without a single
        # api_key_env: the first one is the natural default for voice.
        if not resolved.get("api_key_env") and not resolved.get("api_key"):
            for key in resolved.get("api_keys") or []:
                if isinstance(key, dict) and (key.get("api_key_env") or key.get("api_key")):
                    resolved["api_key_env"] = key.get("api_key_env")
                    resolved["api_key"] = key.get("api_key")
                    break
        return resolved

    @staticmethod
    def _provider_is_local(provider: Any) -> bool:
        name = str(provider or "").strip().lower()
        return not name or name in {"local", "none", "faster-whisper", "faster_whisper", "fasterwhisper"}

    @staticmethod
    def _is_local_whisper_model(model: Any) -> bool:
        """Whether *model* names a faster-whisper size rather than a remote id."""
        return str(model or "").strip().lower() in LOCAL_WHISPER_MODELS

    @staticmethod
    def _remote_stt_model(stt: Dict[str, Any], name: str) -> str:
        """The model id to send to a provider: explicit, else a working default.

        ``small`` (or any faster-whisper size) in ``stt.model`` is a leftover of
        the local setup, not a model the provider knows, so it is ignored.
        """
        model = str(stt.get("model") or "").strip()
        if model and not VoiceService._is_local_whisper_model(model):
            return model
        return DEFAULT_REMOTE_STT_MODELS.get(name, DEFAULT_REMOTE_STT_MODEL)

    def _stt_is_remote(self, config: Dict[str, Any]) -> bool:
        stt = config.get("stt", {}) if isinstance(config.get("stt"), dict) else {}
        provider = stt.get("provider")
        backend = str(stt.get("backend") or "faster-whisper").strip().lower()
        if not self._provider_is_local(provider):
            return True
        if backend in LOCAL_STT_BACKENDS:
            return False
        return True

    def _stt_backend_name(self, config: Dict[str, Any]) -> str:
        stt = config.get("stt", {}) if isinstance(config.get("stt"), dict) else {}
        provider = str(stt.get("provider") or "").strip()
        if provider and not self._provider_is_local(provider):
            return provider
        backend = str(stt.get("backend") or "faster-whisper").strip()
        return backend or "faster-whisper"

    @staticmethod
    def _transcriptions_url(base_url: str) -> str:
        url = str(base_url or "").strip().rstrip("/")
        if not url:
            return ""
        if url.endswith("/audio/transcriptions"):
            return url
        return f"{url}/audio/transcriptions"

    def _effective_stt(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """STT settings with the provider resolved into URL, key, headers, model."""
        stt = dict(config.get("stt") or {}) if isinstance(config.get("stt"), dict) else {}
        effective: Dict[str, Any] = dict(stt)
        remote = self._stt_is_remote(config)
        effective["remote"] = remote
        effective["backend_name"] = self._stt_backend_name(config)
        provider_key = str(stt.get("provider") or "").strip()
        provider = self._resolve_provider(provider_key) if provider_key else {}

        if not remote:
            effective["model"] = stt.get("model") or stt.get("model_size") or "small"
            return effective

        backend = str(stt.get("backend") or "").strip().lower()
        name = provider_key.lower() or backend or "openai"
        base_url = stt.get("base_url") or provider.get("base_url") or ""
        if not base_url:
            if name == "openai":
                base_url = OPENAI_STT_BASE_URL
            elif name == "openrouter":
                base_url = OPENROUTER_STT_BASE_URL
        effective["url"] = self._transcriptions_url(str(base_url))
        env = (
            stt.get("api_key_env")
            or provider.get("api_key_env")
            or ("OPENAI_API_KEY" if name == "openai" else "OPENROUTER_API_KEY")
        )
        effective["api_key_env"] = env
        effective["api_key"] = (
            stt.get("api_key") or provider.get("api_key") or (os.getenv(str(env)) if env else None)
        )
        effective["model"] = self._remote_stt_model(stt, name)
        headers = provider.get("default_headers")
        effective["headers"] = dict(headers) if isinstance(headers, dict) else {}
        effective["timeout"] = float(stt.get("timeout") or provider.get("timeout") or 60.0)
        return effective

    def _tts_backend(self, config: Dict[str, Any]) -> str:
        tts = config.get("tts", {}) if isinstance(config.get("tts"), dict) else {}
        backend = str(tts.get("backend") or "silero").strip().lower()
        provider = str(tts.get("provider") or "").strip()
        if backend == "auto":
            if provider:
                return provider.lower()
            model_path = Path(str(tts.get("model_path", "")))
            if model_path.is_file():
                return "silero"
            return "windows" if windows_speech.available() else "silero"
        if provider:
            return provider.lower()
        return backend or "silero"

    def _tts_is_remote(self, config: Dict[str, Any]) -> bool:
        return self._tts_backend(config) not in LOCAL_TTS_BACKENDS

    @staticmethod
    def _speech_url(base_url: str) -> str:
        url = str(base_url or "").strip().rstrip("/")
        if not url:
            return ""
        if url.endswith("/audio/speech"):
            return url
        if url.endswith("/audio"):
            return f"{url}/speech"
        return f"{url}/audio/speech"

    @staticmethod
    def local_tts_voice(tts: Dict[str, Any]) -> str:
        """The Silero/Windows voice: ``voice`` and ``speaker`` mean the same.

        ``speaker: xenia`` is the shipped default, so a configured ``voice``
        wins over it (otherwise ``voice: aidar`` next to the default speaker
        would silently keep speaking as Xenia).
        """
        voice = str(tts.get("voice") or "").strip()
        speaker = str(tts.get("speaker") or "").strip()
        if speaker and speaker.lower() != DEFAULT_LOCAL_TTS_VOICE:
            return speaker
        return voice or speaker or DEFAULT_LOCAL_TTS_VOICE

    @staticmethod
    def _remote_tts_model(tts: Dict[str, Any], name: str) -> str:
        """The provider's model: explicit, else its working default."""
        model = str(tts.get("model") or "").strip()
        if model and not model.endswith((".pt", ".onnx")):
            return model
        return DEFAULT_REMOTE_TTS_MODELS.get(name, DEFAULT_REMOTE_TTS_MODEL)

    @staticmethod
    def _remote_tts_voice(tts: Dict[str, Any], name: str) -> str:
        """The provider's voice; the local default ``xenia`` is not sent as is."""
        voice = str(tts.get("voice") or "").strip()
        if voice:
            return voice
        speaker = str(tts.get("speaker") or "").strip()
        if speaker and speaker.lower() != DEFAULT_LOCAL_TTS_VOICE:
            return speaker
        return DEFAULT_REMOTE_TTS_VOICES.get(name, DEFAULT_REMOTE_TTS_VOICE)

    def _effective_tts(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """TTS settings with the provider resolved into URL, key, headers, model, voice."""
        tts = dict(config.get("tts") or {}) if isinstance(config.get("tts"), dict) else {}
        backend = self._tts_backend(config)
        effective: Dict[str, Any] = dict(tts)
        effective["backend"] = backend
        effective["remote"] = backend not in LOCAL_TTS_BACKENDS
        if not effective["remote"]:
            effective["voice"] = self.local_tts_voice(tts)
            return effective

        provider_key = str(tts.get("provider") or "").strip()
        provider = self._resolve_provider(provider_key) if provider_key else {}
        name = (provider_key or backend or "openrouter").lower()
        base_url = tts.get("base_url") or provider.get("base_url") or ""
        if base_url:
            effective["url"] = self._speech_url(str(base_url))
        elif name == "openai":
            effective["url"] = OPENAI_TTS_URL
        elif name == "openrouter":
            effective["url"] = OPENROUTER_TTS_URL
        else:
            # No base URL anywhere: leave it empty so status explains what is
            # missing instead of silently posting at an unrelated provider.
            effective["url"] = ""

        env = (
            tts.get("api_key_env")
            or provider.get("api_key_env")
            or ("OPENAI_API_KEY" if name == "openai" else "OPENROUTER_API_KEY")
        )
        effective["api_key_env"] = env
        effective["api_key"] = (
            tts.get("api_key") or provider.get("api_key") or (os.getenv(str(env)) if env else None)
        )
        effective["model"] = self._remote_tts_model(tts, name)
        effective["voice"] = self._remote_tts_voice(tts, name)
        headers = provider.get("default_headers")
        effective["headers"] = dict(headers) if isinstance(headers, dict) else {}
        effective["response_format"] = tts.get("response_format") or "mp3"
        effective["timeout"] = float(tts.get("timeout") or provider.get("timeout") or 60.0)
        return effective

    def get_status(self) -> Dict[str, Any]:
        config = self.voice_config()
        stt_cfg = config.get("stt", {})
        tts_cfg = config.get("tts", {})

        stt_remote = self._stt_is_remote(config)
        effective_stt = self._effective_stt(config)
        stt_backend = self._stt_backend_name(config)
        stt_provider = str(stt_cfg.get("provider") or "").strip() or None
        if stt_remote:
            # The model may come from DEFAULT_REMOTE_STT_MODELS: judging by the
            # raw config would call a perfectly working provider broken.
            stt_available = bool(
                effective_stt.get("url")
                and effective_stt.get("model")
                and effective_stt.get("api_key")
            )
            stt_model = effective_stt.get("model")
            stt_device = "remote"
        else:
            stt_available = _module_available("faster_whisper")
            stt_model = stt_cfg.get("model") or stt_cfg.get("model_size", "small")
            stt_device = stt_cfg.get("device", "cuda")

        torch_available = _module_available("torch")
        model_path = Path(str(tts_cfg.get("model_path", "")))
        tts_model_found = model_path.exists()
        backend = self._tts_backend(config)
        tts_remote = backend not in LOCAL_TTS_BACKENDS
        effective_tts = self._effective_tts(config)
        tts_provider = str(tts_cfg.get("provider") or "").strip() or (backend if tts_remote else None)
        windows_available = backend == "windows" and windows_speech.available()
        remote_available = tts_remote and bool(
            effective_tts.get("url")
            and effective_tts.get("api_key")
            and effective_tts.get("model")
        )

        issues: list = []
        if stt_remote and not stt_available:
            issues.append(self._remote_stt_issue(effective_stt))
        elif not stt_remote and not stt_available:
            issues.append(
                "faster-whisper is not installed; STT unavailable "
                "(pip install faster-whisper)"
            )
        if tts_remote and not remote_available:
            issues.append(self._remote_tts_issue(effective_tts))
        elif backend == "windows" and not windows_available:
            issues.append("Windows speech is unavailable; install a Russian Windows voice or configure Silero.")
        elif backend == "silero" and not torch_available:
            issues.append("torch is not installed; TTS unavailable (pip install torch)")
        elif backend == "silero" and not tts_model_found:
            issues.append(
                f"Silero TTS model not found at {model_path}; "
                "set voice.tts.model_path or place speech-text/model.pt"
            )
        if not self.enabled(config):
            issues.append("Voice features are disabled in configuration")

        status = {
            "enabled": self.enabled(config),
            "stt_available": stt_available,
            "tts_available": remote_available or windows_available or (backend == "silero" and torch_available and tts_model_found),
            "stt_backend": stt_backend,
            "stt_provider": stt_provider,
            "tts_provider": tts_provider,
            "tts_backend": backend,
            "stt_ready": self._stt_ready,
            "tts_ready": self._tts_ready,
            "issues": issues,
            "stt_model": stt_model,
            "stt_device": stt_device,
            "tts_model": (
                effective_tts.get("model")
                if tts_remote
                else (str(model_path) if backend == "silero" else None)
            ),
            "tts_voice": (
                effective_tts.get("voice") if tts_remote else self.local_tts_voice(tts_cfg)
            ),
            "providers": self.providers_status(),
            "tts_device": "remote" if tts_remote else tts_cfg.get("device", "cpu"),
        }
        return status

    def _remote_stt_issue(self, effective_stt: Dict[str, Any]) -> str:
        """A human-readable reason remote STT is not usable yet."""
        missing = []
        if not effective_stt.get("url"):
            missing.append("a base URL (voice.stt.base_url or voice.stt.provider)")
        if not effective_stt.get("model"):
            missing.append("a model (voice.stt.model)")
        if not effective_stt.get("api_key"):
            env = effective_stt.get("api_key_env") or "OPENAI_API_KEY"
            missing.append(f"an API key in {env}")
        if not missing:
            return "Remote STT is not configured."
        return "Remote STT needs " + ", ".join(missing) + "."

    def _remote_tts_issue(self, effective_tts: Dict[str, Any]) -> str:
        """A human-readable reason remote TTS is not usable yet."""
        missing = []
        if not effective_tts.get("url"):
            missing.append("a base URL (voice.tts.base_url or voice.tts.provider)")
        if not effective_tts.get("model"):
            missing.append("a model (voice.tts.model)")
        if not effective_tts.get("api_key"):
            env = effective_tts.get("api_key_env") or "OPENROUTER_API_KEY"
            missing.append(f"an API key in {env}")
        if not missing:
            return "Remote TTS is not configured."
        return "Remote TTS needs " + ", ".join(missing) + "."

    def providers_status(self) -> Dict[str, Any]:
        """Every known provider with its key source and whether the key is set.

        The settings UI lists this so a user picks a provider that actually
        works instead of guessing whether ``OPENAI_API_KEY`` exists.
        """
        result: Dict[str, Any] = {}
        for name in self._provider_entries():
            entry = self._resolve_provider(name)
            env = entry.get("api_key_env")
            api_key = entry.get("api_key")
            result[str(name)] = {
                "base_url": entry.get("base_url"),
                "api_key_env": env,
                "has_key": bool(api_key or (env and os.getenv(str(env)))),
            }
        return result

    def _openrouter_synthesize(self, text: str, directory: str, tts: Dict[str, Any]) -> str:
        """Remote OpenAI-compatible TTS: any provider, ``openai`` or ``openrouter``."""
        effective = self._effective_tts({"tts": dict(tts or {})})
        api_key = effective.get("api_key")
        if not api_key:
            key_env = effective.get("api_key_env") or "OPENROUTER_API_KEY"
            raise VoiceUnavailableError(f"Remote TTS API key is missing in {key_env}")
        spoken_text = self._apply_pronunciations(text, tts.get("pronunciations"))
        headers = {"Authorization": f"Bearer {api_key}"}
        headers.update(effective.get("headers") or {})
        body = {
            "model": str(effective.get("model")),
            "voice": str(effective.get("voice")),
            "input": spoken_text,
            "response_format": str(effective.get("response_format") or "mp3"),
        }
        response = None
        with httpx.Client(timeout=float(effective.get("timeout", 60)), trust_env=False) as client:
            for attempt in range(4):
                response = client.post(
                    str(effective.get("url") or OPENROUTER_TTS_URL),
                    headers=headers,
                    json=body,
                )
                if response.status_code not in TEMPORARY_TTS_STATUSES or attempt == 3:
                    break
                time.sleep(min(4.0, 0.5 * (2**attempt)))
        assert response is not None
        response.raise_for_status()
        content_type = response.headers.get("content-type", "").split(";", 1)[0]
        content = response.content
        wav_path = Path(directory) / "remote-speech.wav"
        if content_type in {"audio/wav", "audio/x-wav", "audio/wave"} or content[:4] == b"RIFF":
            wav_path.write_bytes(content)
            return str(wav_path)
        # ``content_type`` is what the provider says; the first frames are what
        # the bytes are. A provider that mislabels its payload must not send a
        # JSON error body to the browser as if it were speech.
        mp3_signature = content[:3] == b"ID3" or (
            len(content) >= 2 and content[0] == 0xFF and (content[1] & 0xE0) == 0xE0
        )
        if content_type not in {"audio/mpeg", "audio/mp3"} and not mp3_signature:
            raise RuntimeError(
                f"Remote TTS returned {content_type or 'unknown content'} instead of WAV or MP3 audio"
            )
        if content_type in {"audio/mpeg", "audio/mp3"} and not mp3_signature and len(content) < 1024:
            raise RuntimeError(
                f"Remote TTS returned {content_type or 'unknown content'} instead of WAV or MP3 audio"
            )
        mp3_path = Path(directory) / "remote-speech.mp3"
        mp3_path.write_bytes(content)
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            # Every browser plays MP3 natively (``new Audio(URL.createObjectURL(blob))``),
            # so a host without ffmpeg still speaks: the bytes go out as they came.
            return str(mp3_path)
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(mp3_path),
             "-ac", "1", "-ar", str(int(tts.get("sample_rate", effective.get("sample_rate", 24000)))), "-c:a", "pcm_s16le", str(wav_path)],
            capture_output=True, timeout=45,
        )
        if result.returncode or not wav_path.exists():
            detail = result.stderr.decode("utf-8", errors="replace")[-600:]
            raise RuntimeError(f"Could not decode remote TTS audio: {detail}")
        return str(wav_path)

    def _synthesize_file(self, text: str, directory: str) -> str:
        config = self._processor._config
        backend = self._tts_backend(config)
        if backend not in LOCAL_TTS_BACKENDS:
            return self._openrouter_synthesize(text, directory, config["tts"])
        if backend == "windows":
            spoken_text = self._apply_pronunciations(text, config["tts"].get("pronunciations"))
            return windows_speech.synthesize(spoken_text, directory, sample_rate=int(config["tts"].get("sample_rate", 24000)))
        return self._processor._sync_synthesize(text, directory, None, "wav")

    @staticmethod
    def _apply_pronunciations(text: str, pronunciations: Any) -> str:
        """Replace ``pronunciations`` entries (whole words, no case sensitivity).

        The same dictionary serves every engine: local Silero, Windows and the
        remote providers all speak only the words it defines.
        """
        if not isinstance(pronunciations, dict) or not pronunciations:
            return text
        spoken = text
        for source, pronunciation in pronunciations.items():
            if not str(source):
                continue
            spoken = re.sub(
                rf"(?<!\w){re.escape(str(source))}(?!\w)",
                str(pronunciation),
                spoken,
                flags=re.IGNORECASE,
            )
        return spoken
    # ── Busy-slot bookkeeping (bounded backlog: exactly one slot per engine)

    def _try_acquire(self, engine: str) -> bool:
        with self._busy_guard:
            if getattr(self, f"_{engine}_busy") or self._closed:
                return False
            setattr(self, f"_{engine}_busy", True)
            return True

    def _release(self, engine: str) -> None:
        with self._busy_guard:
            setattr(self, f"_{engine}_busy", False)

    def is_busy(self, engine: str) -> bool:
        with self._busy_guard:
            return bool(getattr(self, f"_{engine}_busy"))

    async def _run_worker(self, engine: str, func: Callable[..., Any], *args: Any) -> Any:
        """Run ``func`` on the engine's single-thread executor.

        The busy slot is released in the worker thread's ``finally`` block, so
        it remains held until the native call returns even if the awaiting
        asyncio task is cancelled (``asyncio.shield`` keeps the concurrent
        future alive).
        """
        executor: ThreadPoolExecutor = getattr(self, f"_{engine}_executor")
        try:
            future = executor.submit(func, *args)
        except Exception:
            self._release(engine)
            raise
        wrapped = asyncio.wrap_future(future)
        try:
            return await asyncio.shield(wrapped)
        except asyncio.CancelledError:
            wrapped.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
            # Native work continues to completion in the worker thread; the
            # thread's finally block releases the slot.
            raise

    # ── Worker thread bodies (temp dir lifecycle fully inside the thread) ──

    def _remote_transcribe(self, wav_bytes: bytes, stt: Dict[str, Any]) -> str:
        """POST ``audio.wav`` to an OpenAI-compatible ``/audio/transcriptions``."""
        url = str(stt.get("url") or "")
        if not url:
            raise VoiceUnavailableError("Remote STT has no base URL; set voice.stt.base_url or voice.stt.provider")
        api_key = stt.get("api_key")
        if not api_key:
            key_env = stt.get("api_key_env") or "OPENAI_API_KEY"
            raise VoiceUnavailableError(f"Remote STT API key is missing in {key_env}")
        headers = {"Authorization": f"Bearer {api_key}"}
        headers.update(stt.get("headers") or {})
        data = {"model": str(stt.get("model"))}
        # The settings pane offers "auto": a provider detects the language when
        # none is sent, and does not accept the literal string.
        language = str(stt.get("language") or "").strip()
        if language.lower() in {"", "auto", "none", "detect"}:
            language = None
        if language:
            data["language"] = str(language)
        prompt = stt.get("initial_prompt")
        if prompt:
            data["prompt"] = str(prompt)
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}

        response = None
        with httpx.Client(timeout=float(stt.get("timeout") or 60.0), trust_env=False) as client:
            for attempt in range(4):
                response = client.post(url, headers=headers, files=files, data=data)
                if response.status_code not in TEMPORARY_TTS_STATUSES or attempt == 3:
                    break
                time.sleep(min(4.0, 0.5 * (2**attempt)))
        assert response is not None
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError:
            return response.text.strip()
        if isinstance(payload, dict):
            return str(payload.get("text") or "").strip()
        return str(payload).strip()

    def _stt_work(self, wav_bytes: bytes) -> Dict[str, Any]:
        try:
            config = getattr(self._processor, "_config", None) or self.voice_config()
            effective = self._effective_stt(config)
            if effective.get("remote"):
                started = time.monotonic()
                text = self._remote_transcribe(wav_bytes, effective)
                elapsed_ms = round((time.monotonic() - started) * 1000)
                self._stt_ready = True
                return {"text": text, "elapsed_ms": elapsed_ms}
            with tempfile.TemporaryDirectory(prefix="grid-voice-stt-") as tmp:
                audio_path = str(Path(tmp) / "audio.wav")
                Path(audio_path).write_bytes(wav_bytes)
                started = time.monotonic()
                text = self._processor._sync_transcribe(audio_path)
                elapsed_ms = round((time.monotonic() - started) * 1000)
            self._stt_ready = True
            return {"text": text, "elapsed_ms": elapsed_ms}
        finally:
            self._release("stt")

    def _tts_work(self, text: str) -> bytes:
        try:
            with tempfile.TemporaryDirectory(prefix="grid-voice-tts-") as tmp:
                out_path = self._synthesize_file(text, tmp)
                wav_bytes = Path(str(out_path)).read_bytes()
            self._tts_ready = True
            return wav_bytes
        finally:
            self._release("tts")

    def _stt_warmup_work(self) -> Dict[str, Any]:
        try:
            config = getattr(self._processor, "_config", None) or self.voice_config()
            if self._stt_is_remote(config):
                # No local model to load: a remote endpoint has no warmup.
                return {"warmed": True, "remote": True}
            with tempfile.TemporaryDirectory(prefix="grid-voice-stt-warmup-") as tmp:
                audio_path = str(Path(tmp) / "silence.wav")
                Path(audio_path).write_bytes(_silence_wav())
                started = time.monotonic()
                self._processor._sync_transcribe(audio_path)
                elapsed_ms = round((time.monotonic() - started) * 1000)
            self._stt_ready = True
            return {"warmed": True, "elapsed_ms": elapsed_ms}
        except Exception as exc:
            logger.warning("STT warmup failed: %s", exc)
            return {"warmed": False, "error": str(exc)}
        finally:
            self._release("stt")

    def _tts_warmup_work(self) -> Dict[str, Any]:
        try:
            with tempfile.TemporaryDirectory(prefix="grid-voice-tts-warmup-") as tmp:
                self._synthesize_file("Проверка.", tmp)
            self._tts_ready = True
            return {"warmed": True}
        except Exception as exc:
            logger.warning("TTS warmup failed: %s", exc)
            return {"warmed": False, "error": str(exc)}
        finally:
            self._release("tts")

    # ── Public operations ─────────────────────────────────────────────────

    def _ensure_enabled(self, config: Dict[str, Any]) -> None:
        if not self.enabled(config):
            raise VoiceDisabledError(
                "Voice features are disabled in configuration: install faster-whisper "
                "(speech in) and torch with the Silero model (speech out), configure "
                "voice.stt.provider / voice.tts.provider, or set voice.enabled: true"
            )

    #: Names that keep the local engine; a ``provider`` of this shape says
    #: nothing new about whether the user wants voice at all.
    _LOCAL_PROVIDER_NAMES = frozenset(
        {
            "",
            "auto",
            "local",
            "none",
            "faster-whisper",
            "faster_whisper",
            "fasterwhisper",
            "silero",
            "windows",
        }
    )

    def enabled(self, config: Optional[Dict[str, Any]] = None) -> bool:
        """Whether speech is offered: ``voice.enabled``, or a working engine.

        ``voice.enabled: true`` is the plain switch. A user who configured a
        remote STT or TTS provider (``voice.stt.provider: openai`` and the
        like) has asked for voice by that very act, so the routes must not
        answer 403 "disabled" to a setup that is complete. The same holds for
        a local engine that is actually installed - ``faster-whisper`` for
        speech in, ``torch`` with the Silero model (or Windows voices) for
        speech out: refusing those would hide a working microphone and
        read-aloud button behind a config default.
        """
        config = self.voice_config() if config is None else config
        if config.get("enabled") is True:
            return True
        for section in ("stt", "tts"):
            part = config.get(section)
            if not isinstance(part, dict):
                continue
            provider = str(part.get("provider") or "").strip().lower()
            if provider not in self._LOCAL_PROVIDER_NAMES:
                return True
        return self._local_engine_available(config)

    def _local_engine_available(self, config: Dict[str, Any]) -> bool:
        """Whether a local engine named by *config* exists on this machine.

        Cheap probes only: an import spec, a file, a platform check. Missing
        bits do not hide the controls from the page; the routes then answer
        503 with the exact dependency to install (``get_status`` lists it).
        """
        if not self._stt_is_remote(config) and _module_available("faster_whisper"):
            return True
        backend = self._tts_backend(config)
        if backend not in LOCAL_TTS_BACKENDS:
            return False
        if backend == "windows":
            return windows_speech.available()
        tts = config.get("tts") if isinstance(config.get("tts"), dict) else {}
        model_path = Path(str(tts.get("model_path", "")))
        return _module_available("torch") and model_path.is_file()

    @staticmethod
    def _require_service(user: Any, service: str, label: str) -> None:
        """Tester пользуется речью только по назначению из инвайта."""
        if user is None:
            return
        is_tester = bool(getattr(user, "is_tester", False)) or getattr(user, "account_type", "") == "tester"
        if not is_tester:
            return
        from web_chat.accounts.services import normalize_services

        granted = set(normalize_services(getattr(user, "services", ()) or ()))
        if service not in granted:
            raise VoiceForbiddenError(
                f"{label} is not included in this tester invite."
            )

    async def transcribe(self, wav_bytes: bytes, *, user: Any = None) -> Dict[str, Any]:
        self._require_service(user, "stt", "Speech to text (STT)")
        config = self._refresh_processor_config()
        self._ensure_enabled(config)
        if self._stt_is_remote(config):
            effective = self._effective_stt(config)
            if not (
                effective.get("url")
                and effective.get("model")
                and effective.get("api_key")
            ):
                raise VoiceUnavailableError(
                    self._remote_stt_issue(effective)
                )
        elif not _module_available("faster_whisper"):
            raise VoiceUnavailableError(
                "faster-whisper is not installed; STT unavailable "
                "(pip install faster-whisper)"
            )
        validate_wav(wav_bytes)
        if not self._try_acquire("stt"):
            raise VoiceBusyError("Speech recognition is busy; retry shortly")
        return await self._run_worker("stt", self._stt_work, wav_bytes)

    async def synthesize(self, text: str, *, user: Any = None) -> bytes:
        self._require_service(user, "tts", "Text to speech (TTS)")
        config = self._refresh_processor_config()
        self._ensure_enabled(config)
        backend = self._tts_backend(config)
        if backend not in LOCAL_TTS_BACKENDS:
            effective = self._effective_tts(config)
            if not effective.get("api_key"):
                key_env = effective.get("api_key_env") or "OPENROUTER_API_KEY"
                raise VoiceUnavailableError(f"Remote TTS API key is unavailable in {key_env}.")
            if not (effective.get("url") and effective.get("model")):
                raise VoiceUnavailableError("Remote TTS is not configured: set voice.tts.model and a provider/base_url.")
        elif backend == "windows" and not windows_speech.available():
            raise VoiceUnavailableError("Windows speech is unavailable.")
        elif backend == "silero" and not _module_available("torch"):
            raise VoiceUnavailableError(
                "torch is not installed; TTS unavailable (pip install torch)"
            )
        model_path = Path(str(config.get("tts", {}).get("model_path", "")))
        if backend == "silero" and not model_path.exists():
            raise VoiceUnavailableError(
                f"Silero TTS model not found at {model_path}; "
                "set voice.tts.model_path or place speech-text/model.pt"
            )
        if not self._try_acquire("tts"):
            raise VoiceBusyError("Speech synthesis is busy; retry shortly")
        return await self._run_worker("tts", self._tts_work, text)

    async def warmup(self, warm_tts: bool = False, *, user: Any = None) -> Dict[str, Any]:
        self._require_service(user, "stt", "Speech to text (STT)")
        if warm_tts:
            self._require_service(user, "tts", "Text to speech (TTS)")
        config = self._refresh_processor_config()
        self._ensure_enabled(config)
        if not self._try_acquire("stt"):
            raise VoiceBusyError("Speech recognition is busy; retry shortly")
        stt_result = await self._run_worker("stt", self._stt_warmup_work)
        tts_result: Optional[Dict[str, Any]] = None
        if warm_tts:
            if not self._try_acquire("tts"):
                raise VoiceBusyError("Speech synthesis is busy; retry shortly")
            tts_result = await self._run_worker("tts", self._tts_warmup_work)
        return {"stt": stt_result, "tts": tts_result}

    # ── Shutdown (never blocks the event loop) ────────────────────────────

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # wait=False: never blocks the event loop; running native calls are
        # allowed to finish and release their busy slots from their threads.
        for executor in (self._stt_executor, self._tts_executor):
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception:  # pragma: no cover
                logger.exception("Failed to shut down voice executor")


def register_voice_routes(
    app: FastAPI, deployment: Any, *, dependencies: Sequence[Any] = ()
) -> VoiceService:
    """Register the speech routes on ``app``, configured by ``deployment``.

    One service per app (stored on ``app.state.grid_voice_service``); calling
    this twice on the same app reuses the existing service. There is no
    global service cache. ``dependencies`` run before every route - the web
    chat's identification of the user. The caller closes the service
    (``service.close()``) when the app stops.
    """
    service = getattr(app.state, "grid_voice_service", None)
    if service is not None:
        return service
    service = VoiceService(deployment)
    app.state.grid_voice_service = service
    # A single lifecycle-owned local STT service for HTTP, chat and Telegram.
    # Headless Telegram sessions have no request/app from which to retrieve it.
    deployment.voice_service = service
    dependencies = list(dependencies)
    identify = next(
        (getattr(dep, "dependency", None) for dep in dependencies
         if callable(getattr(dep, "dependency", None))),
        None,
    )
    user_dep = Depends(identify) if identify is not None else None

    def _accepts_user(fn: Any) -> bool:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        return "user" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    async def _call_service(fn: Any, *args: Any, user: Any = None, **kwargs: Any) -> Any:
        if _accepts_user(fn):
            return await fn(*args, user=user, **kwargs)
        return await fn(*args, **kwargs)

    def _error_response(exc: Exception, fallback_detail: str) -> HTTPException:
        if isinstance(exc, VoiceInputError):
            return HTTPException(status_code=exc.status_code, detail=str(exc))
        if isinstance(exc, VoiceBusyError):
            return HTTPException(status_code=429, detail=str(exc))
        if isinstance(exc, (VoiceDisabledError, VoiceForbiddenError)):
            return HTTPException(status_code=403, detail=str(exc))
        if isinstance(exc, VoiceUnavailableError):
            return HTTPException(status_code=503, detail=str(exc))
        logger.exception("Voice operation failed")
        return HTTPException(status_code=503, detail=f"{fallback_detail}: {exc}")

    @app.get("/api/voice/status", dependencies=dependencies)
    async def voice_status(user: Any = user_dep) -> JSONResponse:
        return JSONResponse(service.get_status())

    @app.post("/api/voice/transcribe", dependencies=dependencies)
    async def voice_transcribe(request: Request, user: Any = user_dep) -> JSONResponse:
        content_type = (request.headers.get("content-type") or "").split(";")[0]
        content_type = content_type.strip().lower()
        if content_type == "multipart/form-data":
            raise HTTPException(
                status_code=400,
                detail="Expected raw audio/wav request bytes, not multipart form data",
            )
        if content_type and content_type not in TRANSCRIBE_CONTENT_TYPES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported content type {content_type}; expected audio/wav",
            )

        chunks = []
        total = 0
        try:
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_UPLOAD_SIZE:
                    raise VoiceInputError(
                        f"Audio payload exceeds {MAX_UPLOAD_SIZE} bytes", status_code=413
                    )
                chunks.append(chunk)
        except VoiceInputError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
        wav_bytes = b"".join(chunks)

        try:
            result = await _call_service(service.transcribe, wav_bytes, user=user)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise _error_response(exc, "Speech recognition failed") from exc
        return JSONResponse(result)

    @app.post("/api/voice/synthesize", dependencies=dependencies)
    async def voice_synthesize(payload: SynthesizeRequest, user: Any = user_dep) -> Response:
        try:
            wav_bytes = await _call_service(service.synthesize, payload.text, user=user)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise _error_response(exc, "Speech synthesis failed") from exc
        # The bytes say what they are: WAV from the local engine, or MP3 when a
        # remote provider answered and the host has no ffmpeg to transcode it.
        # The browser plays either (``new Audio(URL.createObjectURL(blob))``),
        # but only when the MIME type matches the payload.
        if wav_bytes[:4] == b"RIFF":
            media_type, filename = "audio/wav", "speech.wav"
        elif wav_bytes[:4] == b"OggS":
            media_type, filename = "audio/ogg", "speech.ogg"
        else:
            media_type, filename = "audio/mpeg", "speech.mp3"
        return Response(
            content=wav_bytes,
            media_type=media_type,
            headers={"Content-Disposition": f'inline; filename="{filename}"'},
        )

    @app.post("/api/voice/warmup", dependencies=dependencies)
    async def voice_warmup(payload: Optional[WarmupRequest] = None, user: Any = user_dep) -> JSONResponse:
        warm_tts = bool(payload is not None and payload.tts)
        try:
            result = await _call_service(service.warmup, warm_tts=warm_tts, user=user)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise _error_response(exc, "Voice warmup failed") from exc
        return JSONResponse(result)

    return service
