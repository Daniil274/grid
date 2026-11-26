"""Tests for the web chat voice backend (web_chat/voice.py).

Uses the real FastAPI routing stack (TestClient / httpx ASGI transport) with a
fully mocked core SpeechProcessor — no GPU, no model downloads, no network.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import io
import struct
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import web_chat.voice as voice_module
from web_chat.voice import (
    DEFAULT_VOICE_CONFIG,
    MAX_AUDIO_DURATION_SEC,
    MAX_TTS_TEXT_LENGTH,
    MAX_UPLOAD_SIZE,
    register_voice_routes,
    validate_wav,
)


# ─── Helpers ──────────────────────────────────────────────────────────────

def create_wav_file(
    sample_rate: int = 16000,
    duration_sec: float = 1.0,
    channels: int = 1,
    bits_per_sample: int = 16,
    truncate_bytes: int = 0,
) -> bytes:
    """Create a valid mono PCM16 WAV file (optionally truncated)."""
    num_frames = max(0, int(sample_rate * duration_sec))
    block_align = channels * (bits_per_sample // 8)
    byte_rate = sample_rate * block_align
    data_size = num_frames * block_align

    wav = io.BytesIO()
    wav.write(b"RIFF")
    wav.write(struct.pack("<I", 36 + data_size))
    wav.write(b"WAVE")
    wav.write(b"fmt ")
    wav.write(struct.pack("<I", 16))
    wav.write(struct.pack("<H", 1))  # PCM
    wav.write(struct.pack("<H", channels))
    wav.write(struct.pack("<I", sample_rate))
    wav.write(struct.pack("<I", byte_rate))
    wav.write(struct.pack("<H", block_align))
    wav.write(struct.pack("<H", bits_per_sample))
    wav.write(b"data")
    wav.write(struct.pack("<I", data_size))
    wav.write(b"\x00" * data_size)

    data = wav.getvalue()
    if truncate_bytes:
        data = data[: max(0, len(data) - truncate_bytes)]
    return data


def make_riff_wav(data_bytes: int = 64) -> bytes:
    """Minimal RIFF/WAVE payload used as fake TTS output."""
    payload = b"\x01" * data_bytes
    return (
        b"RIFF"
        + struct.pack("<I", 36 + len(payload))
        + b"WAVE"
        + b"fmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
        + b"data"
        + struct.pack("<I", len(payload))
        + payload
    )


# ─── Fixtures ─────────────────────────────────────────────────────────────

@contextlib.contextmanager
def no_local_engine():
    """No local STT/TTS on this machine: ``enabled: false`` really is off."""
    with patch.object(voice_module, "_module_available", return_value=False), patch.object(
        voice_module.windows_speech, "available", return_value=False
    ):
        yield


@pytest.fixture
def runtime(tmp_path):
    """A mocked deployment with a valid voice config and model file."""
    model_path = tmp_path / "models" / "model.pt"
    model_path.parent.mkdir(parents=True, exist_ok=True)
    model_path.write_bytes(b"fake-silero-model")

    rt = MagicMock(name="runtime")
    rt.config_path = tmp_path / "config.yaml"
    rt.config_dict.return_value = {
        "voice": {
            "enabled": True,
            "stt": {
                "model_size": "small",
                "device": "cpu",
                "language": "ru",
                "beam_size": 1,
            },
            "tts": {
                "model_path": str(model_path),
                "device": "cpu",
                "speaker": "xenia",
                "sample_rate": 24000,
            },
        }
    }
    # Voice settings come from the same file in these tests.
    rt.voice_config_dict = rt.config_dict
    rt.voice_source.return_value = (rt.config_path, rt.config)
    return rt


@pytest.fixture
def deps_available():
    """Pretend torch / faster_whisper are importable without importing them."""
    with patch.object(voice_module, "_module_available", return_value=True):
        yield


@pytest.fixture
def processor_factory():
    """Build a mocked core SpeechProcessor with realistic sync methods."""
    created = []

    def factory() -> MagicMock:
        proc = MagicMock(name="SpeechProcessor")
        proc.transcribed_paths = []
        proc.synthesized_calls = []

        def sync_transcribe(path: str) -> str:
            proc.transcribed_paths.append(path)
            return "mock transcription"

        def sync_synthesize(text, out_dir, speaker=None, format="ogg"):
            proc.synthesized_calls.append((text, out_dir, format))
            out = Path(out_dir) / "speech.wav"
            out.write_bytes(make_riff_wav())
            return str(out)

        proc._sync_transcribe.side_effect = sync_transcribe
        proc._sync_synthesize.side_effect = sync_synthesize
        created.append(proc)
        return proc

    yield factory


@pytest.fixture
def voice_app(runtime, processor_factory, deps_available):
    """FastAPI app with voice routes and a mocked Processor."""
    proc = processor_factory()
    with patch.object(voice_module, "SpeechProcessor", return_value=proc) as mock_cls:
        app = FastAPI()
        service = register_voice_routes(app, runtime)
        app.state.test_processor = proc
        app.state.test_processor_class = mock_cls
        app.state.test_service = service
        yield app


# ─── WAV validation ───────────────────────────────────────────────────────

def test_auto_windows_fallback_uses_local_synthesizer(voice_app, runtime, monkeypatch):
    cfg = runtime.config_dict.return_value["voice"]["tts"]
    cfg["backend"] = "auto"
    Path(cfg["model_path"]).unlink()
    monkeypatch.setattr(voice_module.windows_speech, "available", lambda: True)
    paths = []

    def synth(text, directory, **kwargs):
        path = Path(directory) / "windows.wav"
        path.write_bytes(make_riff_wav())
        paths.append(path)
        return str(path)

    monkeypatch.setattr(voice_module.windows_speech, "synthesize", synth)
    with TestClient(voice_app) as client:
        status = client.get("/api/voice/status").json()
        assert status["tts_available"] and status["tts_backend"] == "windows"
        result = client.post("/api/voice/synthesize", json={"text": "Hello"})
        assert result.status_code == 200 and result.content.startswith(b"RIFF")
    assert paths and not paths[0].exists()


def test_explicit_silero_never_silently_switches_backend(voice_app, runtime, monkeypatch):
    cfg = runtime.config_dict.return_value["voice"]["tts"]
    cfg["backend"] = "silero"
    Path(cfg["model_path"]).unlink()
    monkeypatch.setattr(voice_module.windows_speech, "available", lambda: True)
    with TestClient(voice_app) as client:
        assert client.get("/api/voice/status").json()["tts_available"] is False
        assert client.post("/api/voice/synthesize", json={"text": "Hello"}).status_code == 503


def test_openrouter_backend_reports_remote_and_returns_decoded_wav(voice_app, runtime, monkeypatch):
    cfg = runtime.config_dict.return_value["voice"]["tts"]
    cfg.update({
        "backend": "openrouter",
        "model": "x-ai/grok-voice-tts-1.0",
        "voice": "eve",
        "api_key_env": "TEST_OPENROUTER_KEY",
    })
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    calls = []

    def synth(text, directory, tts):
        calls.append((text, tts["model"], tts["voice"]))
        path = Path(directory) / "remote.wav"
        path.write_bytes(make_riff_wav())
        return str(path)

    monkeypatch.setattr(voice_app.state.test_service, "_openrouter_synthesize", synth)
    with TestClient(voice_app) as client:
        status = client.get("/api/voice/status").json()
        assert status["tts_available"] is True
        assert status["tts_backend"] == "openrouter"
        assert status["tts_device"] == "remote"
        response = client.post("/api/voice/synthesize", json={"text": "Привет"})
    assert response.status_code == 200 and response.content.startswith(b"RIFF")
    assert calls == [("Привет", "x-ai/grok-voice-tts-1.0", "eve")]


def test_openrouter_backend_requires_configured_key(voice_app, runtime, monkeypatch):
    cfg = runtime.config_dict.return_value["voice"]["tts"]
    cfg.update({"backend": "openrouter", "model": "x-ai/grok-voice-tts-1.0", "voice": "eve", "api_key_env": "MISSING_TTS_KEY"})
    monkeypatch.delenv("MISSING_TTS_KEY", raising=False)
    with TestClient(voice_app) as client:
        status = client.get("/api/voice/status").json()
        assert status["tts_available"] is False
        assert client.post("/api/voice/synthesize", json={"text": "Привет"}).status_code == 503

class TestValidateWav:
    def test_valid(self):
        result = validate_wav(create_wav_file(sample_rate=16000, duration_sec=2))
        assert result["channels"] == 1
        assert result["bits_per_sample"] == 16
        assert result["sample_rate"] == 16000
        assert result["duration_sec"] == pytest.approx(2.0)

    def test_too_short(self):
        with pytest.raises(ValueError, match="too short"):
            validate_wav(b"RIFF")

    def test_invalid_header(self):
        with pytest.raises(ValueError, match="RIFF"):
            validate_wav(b"XXXX" + b"\x00" * 40)

    def test_truncated(self):
        wav = create_wav_file(duration_sec=1)
        with pytest.raises(ValueError, match="Truncated"):
            validate_wav(wav[: len(wav) - 100])

    def test_stereo_rejected(self):
        with pytest.raises(ValueError, match="mono"):
            validate_wav(create_wav_file(channels=2))

    def test_non_16bit_rejected(self):
        with pytest.raises(ValueError, match="16-bit"):
            validate_wav(create_wav_file(bits_per_sample=8))

    @pytest.mark.parametrize("rate", [7999, 48001])
    def test_sample_rate_out_of_range(self, rate):
        with pytest.raises(ValueError, match="sample rate"):
            validate_wav(create_wav_file(sample_rate=rate))

    def test_duration_exceeds_limit(self):
        wav = create_wav_file(sample_rate=8000, duration_sec=MAX_AUDIO_DURATION_SEC + 1)
        with pytest.raises(ValueError, match="duration"):
            validate_wav(wav)

    def test_no_samples(self):
        with pytest.raises(ValueError, match="no audio samples"):
            validate_wav(create_wav_file(duration_sec=0))

    def test_size_exceeds_limit(self):
        with pytest.raises(ValueError) as excinfo:
            validate_wav(b"\x00" * (MAX_UPLOAD_SIZE + 1))
        assert excinfo.value.status_code == 413


# ─── Status ───────────────────────────────────────────────────────────────

class TestStatus:
    def test_status_fields(self, voice_app):
        client = TestClient(voice_app)
        resp = client.get("/api/voice/status")
        assert resp.status_code == 200
        data = resp.json()
        for key in (
            "enabled",
            "stt_available",
            "tts_available",
            "stt_ready",
            "tts_ready",
            "issues",
            "stt_model",
            "stt_device",
            "tts_device",
        ):
            assert key in data
        assert data["enabled"] is True
        assert data["stt_available"] is True
        assert data["tts_available"] is True
        assert data["stt_ready"] is False
        assert data["tts_ready"] is False
        assert data["issues"] == []
        assert data["stt_model"] == "small"
        assert data["stt_device"] == "cpu"
        assert data["tts_device"] == "cpu"

    def test_status_missing_deps(self, voice_app):
        with patch.object(voice_module, "_module_available", return_value=False):
            client = TestClient(voice_app)
            data = client.get("/api/voice/status").json()
        assert data["stt_available"] is False
        assert data["tts_available"] is False
        joined = " ".join(data["issues"])
        assert "faster-whisper" in joined
        assert "torch" in joined

    def test_status_missing_model(self, voice_app, runtime):
        missing = Path(runtime.config_path).parent / "nope" / "model.pt"
        cfg = runtime.config_dict.return_value
        cfg["voice"]["tts"]["model_path"] = str(missing)
        client = TestClient(voice_app)
        data = client.get("/api/voice/status").json()
        assert data["tts_available"] is False
        assert str(missing) in " ".join(data["issues"])

    def test_status_does_not_import_heavy_modules(self, voice_app):
        service = voice_app.state.test_service
        real_import = builtins.__import__

        def guarded(name, *args, **kwargs):
            root = name.split(".")[0]
            if root in ("torch", "faster_whisper"):
                raise AssertionError(f"status imported heavy module: {name}")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=guarded):
            status = service.get_status()
        assert status["enabled"] is True

    def test_status_after_transcribe_marks_stt_ready(self, voice_app):
        client = TestClient(voice_app)
        wav = create_wav_file()
        assert client.post(
            "/api/voice/transcribe", content=wav, headers={"content-type": "audio/wav"}
        ).status_code == 200
        data = client.get("/api/voice/status").json()
        assert data["stt_ready"] is True
        assert data["tts_ready"] is False

    def test_no_model_load_at_startup_or_status(self, voice_app):
        proc = voice_app.state.test_processor
        proc._sync_transcribe.assert_not_called()
        proc._sync_synthesize.assert_not_called()
        client = TestClient(voice_app)
        assert client.get("/api/voice/status").status_code == 200
        proc._sync_transcribe.assert_not_called()
        proc._sync_synthesize.assert_not_called()


# ─── Transcribe ───────────────────────────────────────────────────────────

class TestTranscribe:
    def test_valid_raw_wav(self, voice_app):
        proc = voice_app.state.test_processor
        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/transcribe",
            content=create_wav_file(),
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["text"] == "mock transcription"
        assert isinstance(data["elapsed_ms"], int)
        # TemporaryDirectory lifecycle is inside the thread: cleaned up already.
        assert proc.transcribed_paths, "processor was not invoked"
        assert not Path(proc.transcribed_paths[0]).exists()
        assert not Path(proc.transcribed_paths[0]).parent.exists()

    def test_octet_stream_allowed(self, voice_app):
        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/transcribe",
            content=create_wav_file(),
            headers={"content-type": "application/octet-stream"},
        )
        assert resp.status_code == 200

    def test_multipart_rejected(self, voice_app):
        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/transcribe",
            files={"file": ("test.wav", create_wav_file(), "audio/wav")},
        )
        assert resp.status_code == 400
        assert "multipart" in resp.json()["detail"].lower()

    def test_wrong_content_type_rejected(self, voice_app):
        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/transcribe",
            content=create_wav_file(),
            headers={"content-type": "text/plain"},
        )
        assert resp.status_code == 400

    def test_invalid_wav_body(self, voice_app):
        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/transcribe",
            content=b"this is not a wav file",
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 400

    def test_truncated_wav(self, voice_app):
        client = TestClient(voice_app)
        wav = create_wav_file(duration_sec=1)
        resp = client.post(
            "/api/voice/transcribe",
            content=wav[: len(wav) - 50],
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 400
        assert "truncated" in resp.json()["detail"].lower()

    def test_duration_exceeds_limit(self, voice_app):
        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/transcribe",
            content=create_wav_file(
                sample_rate=8000, duration_sec=MAX_AUDIO_DURATION_SEC + 1
            ),
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 400
        assert "duration" in resp.json()["detail"].lower()

    def test_payload_too_large(self, voice_app):
        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/transcribe",
            content=b"\x00" * (MAX_UPLOAD_SIZE + 1),
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 413

    def test_stereo_rejected(self, voice_app):
        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/transcribe",
            content=create_wav_file(channels=2),
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 400
        assert "mono" in resp.json()["detail"].lower()

    def test_inference_error_returns_503(self, voice_app):
        proc = voice_app.state.test_processor
        proc._sync_transcribe.side_effect = RuntimeError("whisper exploded")
        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/transcribe",
            content=create_wav_file(),
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 503
        assert "whisper exploded" in resp.json()["detail"]

    def test_disabled_returns_403(self, voice_app, runtime):
        runtime.config_dict.return_value["voice"]["enabled"] = False
        client = TestClient(voice_app)
        with no_local_engine():
            resp = client.post(
                "/api/voice/transcribe",
                content=create_wav_file(),
                headers={"content-type": "audio/wav"},
            )
            assert resp.status_code == 403
            assert client.get("/api/voice/status").json()["enabled"] is False

    def test_missing_stt_dependency_returns_503(self, voice_app):
        with patch.object(voice_module, "_module_available", return_value=False):
            client = TestClient(voice_app)
            resp = client.post(
                "/api/voice/transcribe",
                content=create_wav_file(),
                headers={"content-type": "audio/wav"},
            )
        assert resp.status_code == 503
        assert "faster-whisper" in resp.json()["detail"]


# ─── Synthesize ───────────────────────────────────────────────────────────

class TestSynthesize:
    def test_returns_riff_wav(self, voice_app):
        proc = voice_app.state.test_processor
        client = TestClient(voice_app)
        resp = client.post("/api/voice/synthesize", json={"text": "Привет мир"})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("audio/wav")
        assert resp.content[:4] == b"RIFF"
        # Web backend must request raw WAV, not the Telegram OGG default.
        assert proc.synthesized_calls
        text, out_dir, fmt = proc.synthesized_calls[0]
        assert text == "Привет мир"
        assert fmt == "wav"
        assert not Path(out_dir).exists()  # temp dir cleaned inside thread

    def test_missing_text_is_422(self, voice_app):
        client = TestClient(voice_app)
        assert client.post("/api/voice/synthesize", json={}).status_code == 422

    def test_invalid_json_is_422(self, voice_app):
        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/synthesize",
            content=b"{not json",
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 422

    def test_text_too_long_is_422(self, voice_app):
        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/synthesize", json={"text": "x" * (MAX_TTS_TEXT_LENGTH + 1)}
        )
        assert resp.status_code == 422

    def test_empty_text_is_422(self, voice_app):
        client = TestClient(voice_app)
        resp = client.post("/api/voice/synthesize", json={"text": ""})
        assert resp.status_code == 422

    def test_missing_model_returns_actionable_503(self, voice_app, runtime):
        missing = Path(runtime.config_path).parent / "gone" / "model.pt"
        runtime.config_dict.return_value["voice"]["tts"]["model_path"] = str(missing)
        client = TestClient(voice_app)
        resp = client.post("/api/voice/synthesize", json={"text": "hello"})
        assert resp.status_code == 503
        assert str(missing) in resp.json()["detail"]

    def test_inference_error_returns_503(self, voice_app):
        proc = voice_app.state.test_processor
        proc._sync_synthesize.side_effect = RuntimeError("silero exploded")
        client = TestClient(voice_app)
        resp = client.post("/api/voice/synthesize", json={"text": "hello"})
        assert resp.status_code == 503
        assert "silero exploded" in resp.json()["detail"]

    def test_disabled_returns_403(self, voice_app, runtime):
        runtime.config_dict.return_value["voice"]["enabled"] = False
        client = TestClient(voice_app)
        with no_local_engine():
            resp = client.post("/api/voice/synthesize", json={"text": "hello"})
            assert resp.status_code == 403

    def test_tts_ready_after_synthesis(self, voice_app):
        client = TestClient(voice_app)
        assert (
            client.post("/api/voice/synthesize", json={"text": "hi"}).status_code == 200
        )
        assert client.get("/api/voice/status").json()["tts_ready"] is True


# ─── Warmup ───────────────────────────────────────────────────────────────

class TestWarmup:
    def test_default_warms_stt_only(self, voice_app):
        proc = voice_app.state.test_processor
        client = TestClient(voice_app)
        resp = client.post("/api/voice/warmup")
        assert resp.status_code == 200
        data = resp.json()
        assert data["stt"]["warmed"] is True
        assert data["tts"] is None
        proc._sync_transcribe.assert_called_once()
        proc._sync_synthesize.assert_not_called()
        # warmup uses a real temp wav that is cleaned up afterwards
        path = proc.transcribed_paths[0]
        assert not Path(path).exists()

    def test_optional_tts_warmup(self, voice_app):
        proc = voice_app.state.test_processor
        client = TestClient(voice_app)
        resp = client.post("/api/voice/warmup", json={"tts": True})
        assert resp.status_code == 200
        data = resp.json()
        assert data["stt"]["warmed"] is True
        assert data["tts"]["warmed"] is True
        proc._sync_transcribe.assert_called_once()
        assert proc._sync_synthesize.call_count == 1
        # STT and TTS run on separate single-thread executors.
        service = voice_app.state.test_service
        assert service._stt_executor is not service._tts_executor

    def test_warmup_failure_reported_not_raised(self, voice_app):
        proc = voice_app.state.test_processor
        proc._sync_transcribe.side_effect = RuntimeError("load failed")
        client = TestClient(voice_app)
        resp = client.post("/api/voice/warmup", json={"tts": False})
        assert resp.status_code == 200
        data = resp.json()
        assert data["stt"]["warmed"] is False
        assert "load failed" in data["stt"]["error"]

    def test_disabled_returns_403(self, voice_app, runtime):
        runtime.config_dict.return_value["voice"]["enabled"] = False
        client = TestClient(voice_app)
        with no_local_engine():
            assert client.post("/api/voice/warmup").status_code == 403


# ─── Busy / cancellation / tempfile lifetime (ASGI transport) ─────────────

class TestBusyAndCancel:
    def test_busy_returns_429_and_cancel_is_cancel_safe(self, voice_app):
        proc = voice_app.state.test_processor
        service = voice_app.state.test_service
        url = "/api/voice/transcribe"
        headers = {"content-type": "audio/wav"}
        wav = create_wav_file()

        started = threading.Event()
        release = threading.Event()
        recorded = {}

        def slow_transcribe(path: str) -> str:
            recorded["path"] = path
            started.set()
            assert release.wait(10), "test timed out waiting for release"
            return "late result"

        proc._sync_transcribe.side_effect = slow_transcribe

        async def scenario() -> None:
            transport = httpx.ASGITransport(app=voice_app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                task = asyncio.create_task(
                    client.post(url, content=wav, headers=headers)
                )
                # Wait until the native (mocked) thread work has started.
                assert await asyncio.to_thread(started.wait, 10)

                # While the single STT slot is busy, the next request gets 429.
                busy_resp = await client.post(url, content=wav, headers=headers)
                assert busy_resp.status_code == 429

                # Cancel the in-flight request: the native thread must keep
                # running (busy slot stays held) and clean its temp dir.
                task.cancel()
                with pytest.raises((asyncio.CancelledError, httpx.RequestError)):
                    await task
                assert service.is_busy("stt")

                release.set()
                deadline = time.monotonic() + 10
                while service.is_busy("stt") and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                assert not service.is_busy("stt")
                # TemporaryDirectory removed even though the request was cancelled.
                assert not Path(recorded["path"]).exists()
                assert not Path(recorded["path"]).parent.exists()

                # Slot is free again: a new request succeeds.
                proc._sync_transcribe.side_effect = lambda path: "mock transcription"
                ok = await client.post(url, content=wav, headers=headers)
                assert ok.status_code == 200
                assert ok.json()["text"] == "mock transcription"

        asyncio.run(scenario())

    def test_tts_busy_returns_429(self, voice_app):
        proc = voice_app.state.test_processor
        service = voice_app.state.test_service
        started = threading.Event()
        release = threading.Event()

        def slow_synthesize(text, out_dir, speaker=None, format="ogg"):
            started.set()
            assert release.wait(10)
            out = Path(out_dir) / "speech.wav"
            out.write_bytes(make_riff_wav())
            return str(out)

        proc._sync_synthesize.side_effect = slow_synthesize

        async def scenario() -> None:
            transport = httpx.ASGITransport(app=voice_app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                task = asyncio.create_task(
                    client.post("/api/voice/synthesize", json={"text": "hello"})
                )
                assert await asyncio.to_thread(started.wait, 10)
                busy = await client.post("/api/voice/synthesize", json={"text": "again"})
                assert busy.status_code == 429
                release.set()
                resp = await task
                assert resp.status_code == 200
                assert resp.content[:4] == b"RIFF"
                assert not service.is_busy("tts")

        asyncio.run(scenario())

    def test_close_shuts_the_executors_down_without_blocking(self, voice_app):
        # The app's owner closes the service when the app stops (web_chat.server).
        service = voice_app.state.test_service
        with TestClient(voice_app) as client:
            assert client.get("/api/voice/status").status_code == 200
        service.close()
        assert service._closed is True
        assert service._stt_executor._shutdown
        assert service._tts_executor._shutdown
        # close() is idempotent and never blocks the event loop.
        service.close()


# ─── Service isolation and configuration ──────────────────────────────────

class TestServiceAndConfig:
    def test_one_service_per_app_no_global_cache(
        self, runtime, processor_factory, deps_available
    ):
        proc = processor_factory()
        with patch.object(
            voice_module, "SpeechProcessor", return_value=proc
        ) as mock_cls:
            app = FastAPI()
            service = register_voice_routes(app, runtime)
            # Re-registering on the same app reuses the service.
            assert register_voice_routes(app, runtime) is service
            assert mock_cls.call_count == 1

            other_rt = MagicMock()
            other_rt.config_path = runtime.config_path
            other_rt.config_dict.return_value = runtime.config_dict.return_value
            other_rt.voice_config_dict = other_rt.config_dict
            other_app = FastAPI()
            other_service = register_voice_routes(other_app, other_rt)
            assert other_service is not service
            assert mock_cls.call_count == 2

    def test_partial_config_deep_merge_no_default_mutation(
        self, runtime, processor_factory, deps_available
    ):
        defaults_snapshot = {
            key: (dict(value) if isinstance(value, dict) else value)
            for key, value in DEFAULT_VOICE_CONFIG.items()
        }
        runtime.config_dict.return_value = {"voice": {"stt": {"language": "en"}}}
        proc = processor_factory()
        with patch.object(voice_module, "SpeechProcessor", return_value=proc):
            app = FastAPI()
            register_voice_routes(app, runtime)
        client = TestClient(app)
        data = client.get("/api/voice/status").json()
        assert data["stt_model"] == "small"  # default preserved
        assert data["stt_device"] == "cuda"  # default preserved
        assert data["tts_device"] == "cpu"
        # Defaults not mutated by the partial override.
        assert (
            DEFAULT_VOICE_CONFIG["stt"]["language"]
            == defaults_snapshot["stt"]["language"]
        )
        assert (
            DEFAULT_VOICE_CONFIG["stt"]["model_size"]
            == defaults_snapshot["stt"]["model_size"]
        )

    def test_relative_model_path_resolved_against_config_parent(
        self, runtime, processor_factory, deps_available
    ):
        model_rel = Path("voice") / "model.pt"
        model_file = runtime.config_path.parent / model_rel
        model_file.parent.mkdir(parents=True, exist_ok=True)
        model_file.write_bytes(b"fake")
        runtime.config_dict.return_value = {
            "voice": {"enabled": True, "tts": {"model_path": str(model_rel)}}
        }
        proc = processor_factory()
        with patch.object(voice_module, "SpeechProcessor", return_value=proc):
            app = FastAPI()
            register_voice_routes(app, runtime)
        client = TestClient(app)
        data = client.get("/api/voice/status").json()
        assert data["tts_available"] is True
        assert data["issues"] == []

    def test_default_model_path_points_to_repo(
        self, runtime, processor_factory, deps_available
    ):
        runtime.config_dict.return_value = {"voice": {}}
        proc = processor_factory()
        with patch.object(voice_module, "SpeechProcessor", return_value=proc):
            app = FastAPI()
            service = register_voice_routes(app, runtime)
        cfg = service.voice_config()
        expected = voice_module.ROOT_DIR / "speech-text" / "model.pt"
        assert cfg["tts"]["model_path"] == str(expected)

    def test_config_reload_is_lazy(self, voice_app, runtime):
        client = TestClient(voice_app)
        runtime.config_dict.return_value["voice"]["stt"]["language"] = "en"
        resp = client.post(
            "/api/voice/transcribe",
            content=create_wav_file(),
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 200
        proc = voice_app.state.test_processor
        assert proc._config["stt"]["language"] == "en"
        assert proc._config["tts"]["speaker"] == "xenia"


# ─── Typed voice config: providers and models (STT/TTS) ───────────────────

class TestVoiceSchemas:
    def test_voice_config_accepts_provider_and_model(self):
        from schemas import GridConfig

        config = GridConfig(
            voice={
                "enabled": True,
                "stt": {"provider": "openrouter", "model": "openai/whisper-large-v3"},
                "tts": {"provider": "openai", "model": "gpt-4o-mini-tts", "voice": "alloy"},
            }
        )
        assert config.voice.enabled is True
        assert config.voice.stt.provider == "openrouter"
        assert config.voice.stt.model == "openai/whisper-large-v3"
        assert config.voice.tts.provider == "openai"
        assert config.voice.tts.model == "gpt-4o-mini-tts"
        assert config.voice.tts.voice == "alloy"
        dumped = config.model_dump()
        assert dumped["voice"]["stt"]["provider"] == "openrouter"
        assert dumped["voice"]["tts"]["model"] == "gpt-4o-mini-tts"

    def test_legacy_voice_document_still_validates(self):
        from schemas import GridConfig

        # Mirrors examples/voice-assistant/config.yaml.example, including the
        # fields the old untyped dict accepted (device_index, pronunciations).
        config = GridConfig(
            voice={
                "enabled": True,
                "decision_model": "jev",
                "auto_route": True,
                "stt": {
                    "model_size": "large-v3-turbo",
                    "device": "cuda",
                    "device_index": 0,
                    "compute_type": "int8_float16",
                    "language": "ru",
                    "beam_size": 5,
                    "initial_prompt": "Mercury, Jev, OpenRouter",
                },
                "tts": {
                    "backend": "openrouter",
                    "model": "x-ai/grok-voice-tts-1.0",
                    "voice": "eve",
                    "api_key_env": "OPENROUTER_API_KEY",
                    "timeout": 60,
                    "sample_rate": 24000,
                    "pronunciations": {"Jev": "Джев"},
                },
            }
        )
        assert config.voice.stt.device_index == 0
        assert config.voice.tts.pronunciations == {"Jev": "Джев"}
        # Unknown/new fields must never break an existing config.
        extra = GridConfig(voice={"stt": {"future_option": True}, "tts": {"backend": "opencode"}})
        assert extra.voice.tts.backend == "opencode"


class _FakeHTTPResponse:
    def __init__(self, *, json_payload=None, text="", content=b"", content_type="application/json", status=200):
        self._json = json_payload
        self.text = text
        self.content = content
        self.status_code = status
        self.headers = {"content-type": content_type}

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _fake_httpx_client(response, calls):
    class FakeClient:
        def __init__(self, *args, **kwargs):
            calls.append({"init": kwargs})

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def post(self, url, headers=None, files=None, data=None, json=None):
            calls.append({"url": url, "headers": dict(headers or {}), "files": files, "data": dict(data or {}), "json": json})
            return response

    return FakeClient


def _provider_deployment(runtime, providers):
    from types import SimpleNamespace

    runtime.model_registry.return_value = SimpleNamespace(providers=providers)
    return runtime


class TestRemoteStt:
    def test_remote_transcribe_posts_to_provider_transcriptions_endpoint(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {
                "openrouter": {
                    "base_url": "https://openrouter.ai/api/v1",
                    "api_key_env": "TEST_OR_KEY",
                    "default_headers": {"X-Provider": "grid"},
                    "timeout": 30,
                }
            },
        )
        voice = runtime.config_dict.return_value["voice"]
        voice["stt"] = {
            "provider": "openrouter",
            "model": "openai/whisper-large-v3",
            "language": "ru",
            "initial_prompt": "Grid",
            "device": "cpu",
        }
        monkeypatch.setenv("TEST_OR_KEY", "sk-test")
        calls: list = []
        response = _FakeHTTPResponse(json_payload={"text": "привет из облака"})
        monkeypatch.setattr(voice_module.httpx, "Client", _fake_httpx_client(response, calls))

        client = TestClient(voice_app)
        resp = client.post(
            "/api/voice/transcribe",
            content=create_wav_file(),
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 200
        assert resp.json()["text"] == "привет из облака"
        assert calls
        call = calls[-1]
        assert call["url"] == "https://openrouter.ai/api/v1/audio/transcriptions"
        assert call["headers"]["Authorization"] == "Bearer sk-test"
        assert call["headers"]["X-Provider"] == "grid"
        assert call["data"]["model"] == "openai/whisper-large-v3"
        assert call["data"]["language"] == "ru"
        assert call["data"]["prompt"] == "Grid"
        filename, payload, content_type = call["files"]["file"]
        assert filename == "audio.wav" and content_type == "audio/wav"
        assert payload[:4] == b"RIFF"

    def test_remote_stt_status_reports_provider_and_model(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_OPENAI_KEY"}},
        )
        runtime.config_dict.return_value["voice"]["stt"] = {
            "provider": "openai",
            "model": "whisper-1",
        }
        monkeypatch.setenv("TEST_OPENAI_KEY", "sk-openai")
        client = TestClient(voice_app)
        status = client.get("/api/voice/status").json()
        assert status["stt_available"] is True
        assert status["stt_backend"] == "openai"
        assert status["stt_provider"] == "openai"
        assert status["stt_model"] == "whisper-1"
        assert status["stt_device"] == "remote"

    def test_remote_stt_without_key_is_unavailable(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_OPENAI_MISSING"}},
        )
        runtime.config_dict.return_value["voice"]["stt"] = {"provider": "openai", "model": "whisper-1"}
        monkeypatch.delenv("TEST_OPENAI_MISSING", raising=False)
        client = TestClient(voice_app)
        assert client.get("/api/voice/status").json()["stt_available"] is False
        resp = client.post(
            "/api/voice/transcribe",
            content=create_wav_file(),
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 503

    def test_local_stt_status_reports_faster_whisper(self, voice_app):
        client = TestClient(voice_app)
        status = client.get("/api/voice/status").json()
        assert status["stt_backend"] == "faster-whisper"
        assert status["stt_provider"] is None
        assert status["stt_model"] == "small"
        assert status["stt_device"] == "cpu"


class TestRemoteTtsProvider:
    def test_remote_tts_resolves_url_and_key_from_provider(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {
                "openrouter": {
                    "base_url": "https://openrouter.ai/api/v1",
                    "api_key_env": "TEST_TTS_PROVIDER_KEY",
                    "default_headers": {"X-Provider": "grid"},
                }
            },
        )
        tts = runtime.config_dict.return_value["voice"]["tts"]
        tts.update({"provider": "openrouter", "model": "custom-tts", "voice": "eve"})
        monkeypatch.setenv("TEST_TTS_PROVIDER_KEY", "sk-tts")
        calls: list = []
        wav = make_riff_wav(2048)
        response = _FakeHTTPResponse(content=wav, content_type="audio/wav")
        monkeypatch.setattr(voice_module.httpx, "Client", _fake_httpx_client(response, calls))

        client = TestClient(voice_app)
        resp = client.post("/api/voice/synthesize", json={"text": "Привет"})
        assert resp.status_code == 200
        assert resp.content == wav
        call = calls[-1]
        assert call["url"] == "https://openrouter.ai/api/v1/audio/speech"
        assert call["headers"]["Authorization"] == "Bearer sk-tts"
        assert call["headers"]["X-Provider"] == "grid"
        assert call["json"]["model"] == "custom-tts"
        assert call["json"]["voice"] == "eve"

    def test_tts_provider_status(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_TTS_OPENAI"}},
        )
        runtime.config_dict.return_value["voice"]["tts"].update(
            {"provider": "openai", "model": "gpt-4o-mini-tts", "voice": "alloy"}
        )
        monkeypatch.setenv("TEST_TTS_OPENAI", "sk-openai")
        client = TestClient(voice_app)
        status = client.get("/api/voice/status").json()
        assert status["tts_available"] is True
        assert status["tts_backend"] == "openai"
        assert status["tts_provider"] == "openai"
        assert status["tts_model"] == "gpt-4o-mini-tts"
        assert status["tts_device"] == "remote"

    def test_tts_provider_without_key_is_unavailable(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_TTS_MISSING"}},
        )
        runtime.config_dict.return_value["voice"]["tts"].update({"provider": "openai", "model": "tts-1"})
        monkeypatch.delenv("TEST_TTS_MISSING", raising=False)
        client = TestClient(voice_app)
        assert client.get("/api/voice/status").json()["tts_available"] is False
        assert client.post("/api/voice/synthesize", json={"text": "hi"}).status_code == 503


class TestRemoteTtsWithoutFfmpeg:
    """A host without ffmpeg still speaks: MP3 bytes go to the browser as is.

    Every browser plays ``audio/mpeg`` through ``new Audio(URL.createObjectURL)``,
    so a missing ffmpeg must not turn remote TTS into a 503.
    """

    @staticmethod
    def _mp3_bytes(size: int = 2048) -> bytes:
        return b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x00" * size

    @staticmethod
    def _remote_tts(runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "TEST_TTS_NFF"}},
        )
        runtime.config_dict.return_value["voice"]["tts"].update(
            {"provider": "openrouter", "model": "custom-tts", "voice": "eve"}
        )
        monkeypatch.setenv("TEST_TTS_NFF", "sk-tts")

    def _serve(self, monkeypatch, content: bytes, content_type: str):
        calls: list = []
        response = _FakeHTTPResponse(content=content, content_type=content_type)
        monkeypatch.setattr(voice_module.httpx, "Client", _fake_httpx_client(response, calls))
        return calls

    def test_mp3_without_ffmpeg_is_returned_as_audio_mpeg(self, voice_app, runtime, monkeypatch):
        self._remote_tts(runtime, monkeypatch)
        mp3 = self._mp3_bytes()
        self._serve(monkeypatch, mp3, "audio/mpeg")
        monkeypatch.setattr(voice_module.shutil, "which", lambda name: None)

        def no_ffmpeg(*args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("subprocess.run must not be called without ffmpeg")

        monkeypatch.setattr(voice_module.subprocess, "run", no_ffmpeg)

        client = TestClient(voice_app)
        resp = client.post("/api/voice/synthesize", json={"text": "Привет"})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("audio/mpeg")
        assert 'filename="speech.mp3"' in resp.headers["content-disposition"]
        assert resp.content == mp3

    def test_mp3_is_transcoded_when_ffmpeg_exists(self, voice_app, runtime, monkeypatch):
        self._remote_tts(runtime, monkeypatch)
        mp3 = self._mp3_bytes()
        self._serve(monkeypatch, mp3, "audio/mpeg")
        monkeypatch.setattr(voice_module.shutil, "which", lambda name: "/usr/bin/ffmpeg")
        commands: list = []

        def fake_run(command, **kwargs):
            commands.append(command)
            Path(command[-1]).write_bytes(make_riff_wav(1024))
            from types import SimpleNamespace

            return SimpleNamespace(returncode=0, stderr=b"")

        monkeypatch.setattr(voice_module.subprocess, "run", fake_run)

        client = TestClient(voice_app)
        resp = client.post("/api/voice/synthesize", json={"text": "Привет"})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("audio/wav")
        assert 'filename="speech.wav"' in resp.headers["content-disposition"]
        assert resp.content[:4] == b"RIFF"
        assert commands and commands[0][0] == "/usr/bin/ffmpeg"
        assert commands[0][-1].endswith("remote-speech.wav")
        assert commands[0][commands[0].index("-i") + 1].endswith("remote-speech.mp3")

    def test_ffmpeg_is_never_used_for_a_wav_answer(self, voice_app, runtime, monkeypatch):
        self._remote_tts(runtime, monkeypatch)
        wav = make_riff_wav(2048)
        self._serve(monkeypatch, wav, "audio/wav")
        monkeypatch.setattr(voice_module.shutil, "which", lambda name: "/usr/bin/ffmpeg")

        def no_ffmpeg(*args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("WAV answers need no transcoding")

        monkeypatch.setattr(voice_module.subprocess, "run", no_ffmpeg)

        client = TestClient(voice_app)
        resp = client.post("/api/voice/synthesize", json={"text": "Привет"})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("audio/wav")
        assert resp.content == wav

    def test_ogg_answer_keeps_its_own_media_type(self, voice_app):
        ogg = b"OggS" + b"\x00" * 100
        app = voice_app
        service = app.state.test_service
        service.synthesize = _returns(app.state.test_service, ogg)
        client = TestClient(app)
        resp = client.post("/api/voice/synthesize", json={"text": "Привет"})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("audio/ogg")
        assert 'filename="speech.ogg"' in resp.headers["content-disposition"]


def _returns(service, payload):
    async def synthesize(text: str) -> bytes:
        return payload

    return synthesize


class TestWhisperCpuFallback:
    def test_cuda_failure_falls_back_to_cpu_int8(self, monkeypatch):
        import sys
        from types import SimpleNamespace

        import core.speech_processor as speech_processor

        calls = []

        class FakeWhisperModel:
            def __init__(self, model_name, device, compute_type, **kwargs):
                calls.append({"model": model_name, "device": device, "compute_type": compute_type})
                if device == "cuda":
                    raise RuntimeError("CUDA driver version is insufficient")

        monkeypatch.setitem(
            sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeWhisperModel)
        )
        proc = speech_processor.SpeechProcessor(
            {"stt": {"model_size": "small", "device": "cuda", "compute_type": "int8_float16"}}
        )
        proc._load_whisper_model()
        assert proc.stt_device == "cpu"
        assert proc.stt_model == "small"
        assert calls[-1] == {"model": "small", "device": "cpu", "compute_type": "int8"}

    def test_local_stt_model_field_wins_over_model_size(self):
        import core.speech_processor as speech_processor

        proc = speech_processor.SpeechProcessor(
            {"stt": {"model": "large-v3-turbo", "model_size": "small", "device": "cpu"}}
        )
        # _load_whisper_model is what reads the name; inspect through a fake.
        import sys
        from types import SimpleNamespace

        calls = []

        class FakeWhisperModel:
            def __init__(self, model_name, device, compute_type, **kwargs):
                calls.append(model_name)

        original = sys.modules.get("faster_whisper")
        sys.modules["faster_whisper"] = SimpleNamespace(WhisperModel=FakeWhisperModel)
        try:
            proc._load_whisper_model()
        finally:
            if original is None:
                sys.modules.pop("faster_whisper", None)
            else:
                sys.modules["faster_whisper"] = original
        assert calls == ["large-v3-turbo"]


class TestPrepareTextForTts:
    """Server-side text preparation must never hand markup to the synthesiser."""

    @staticmethod
    def _prepare(text):
        from core.speech_processor import prepare_text_for_tts

        return prepare_text_for_tts(text)

    def test_fenced_code_blocks_are_dropped(self):
        text = "Привет! Вот код:\n```python\nprint('secret')\n```\nи всё."
        out = self._prepare(text)
        assert "print" not in out.lower()
        assert "secret" not in out.lower()
        assert "Привет" in out and "всё" in out

    def test_unclosed_and_tilde_fences_are_dropped(self):
        assert "print" not in self._prepare("Смотри:\n```\nprint(1)\n").lower()
        assert "echo" not in self._prepare("~~~\necho hi\n~~~\nконец").lower()

    def test_html_tags_stripped_and_script_blocks_removed(self):
        out = self._prepare("Смотри <b>файл</b> и <script>alert(1)</script> тут")
        assert "<b>" not in out and "<script>" not in out
        assert "alert" not in out.lower()
        assert "файл" in out and "тут" in out

    def test_data_urls_and_long_hashes_are_dropped(self):
        text = "Хэш 0123456789abcdef0123456789abcdef и data:image/png;base64,AAAA"
        out = self._prepare(text)
        assert "0123456789abcdef" not in out
        assert "data:image" not in out
        assert "Хэш" in out

    def test_markdown_emphasis_and_links_keep_words(self):
        out = self._prepare("**bold** и _курьсив_ и [документ](https://ex.com/a)")
        assert "*" not in out and "_" not in out
        # Latin words are transliterated, so check they are still spoken
        # (non-empty) rather than checking exact spelling.
        assert len(out.split()) == 5, out
        assert "документ" in out

    def test_paths_lose_separators_but_keep_every_segment(self):
        out = self._prepare("Путь /user/grid/routing.yaml и src/app.py")
        assert "/" not in out and "\\" not in out
        words = out.lower().split()
        # Every path segment must survive; the old rule kept only the last one.
        for segment in ("усер", "грид", "роутинг", "срц", "апп"):
            assert segment in words, (segment, out)

    def test_windows_path_and_home_dir_are_flattened(self):
        out = self._prepare(r"Открой C:\Users\dan\file.txt и ~/notes.md")
        assert "\\" not in out and "/" not in out and ":" not in out
        words = out.lower().split()
        for segment in ("усерс", "дан", "филе", "нотес"):
            assert segment in words, (segment, out)

    def test_slash_pairs_keep_both_sides(self):
        # "STT/TTS" used to be reduced to just "TTS" by the last-segment rule.
        out = self._prepare("STT/TTS")
        assert "/" not in out
        assert len(out.split()) == 2, out

    def test_empty_text_returns_empty(self):
        assert self._prepare("") == ""
        assert self._prepare("```\nonly code\n```") == ""


# ─── Provider defaults: a chosen provider works without extra fields ──────

class TestRemoteSttDefaults:
    """``provider: openai`` alone must be a working STT configuration."""

    def test_status_uses_provider_default_model(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_STT_DEFAULT"}},
        )
        runtime.config_dict.return_value["voice"]["stt"] = {"provider": "openai"}
        monkeypatch.setenv("TEST_STT_DEFAULT", "sk-default")

        status = TestClient(voice_app).get("/api/voice/status").json()
        assert status["stt_available"] is True
        assert status["stt_model"] == "whisper-1"
        assert status["stt_device"] == "remote"

    def test_request_carries_the_default_model_without_it_being_configured(
        self, voice_app, runtime, monkeypatch
    ):
        _provider_deployment(
            runtime,
            {"openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_STT_DEFAULT2"}},
        )
        runtime.config_dict.return_value["voice"]["stt"] = {"provider": "openai"}
        monkeypatch.setenv("TEST_STT_DEFAULT2", "sk-default")
        calls: list = []
        response = _FakeHTTPResponse(json_payload={"text": "ok"})
        monkeypatch.setattr(voice_module.httpx, "Client", _fake_httpx_client(response, calls))

        resp = TestClient(voice_app).post(
            "/api/voice/transcribe",
            content=create_wav_file(),
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 200
        assert calls[-1]["data"]["model"] == "whisper-1"
        assert calls[-1]["url"] == "https://api.openai.com/v1/audio/transcriptions"

    def test_openrouter_default_model(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "TEST_OR_STT"}},
        )
        runtime.config_dict.return_value["voice"]["stt"] = {"provider": "openrouter"}
        monkeypatch.setenv("TEST_OR_STT", "sk-or")

        status = TestClient(voice_app).get("/api/voice/status").json()
        assert status["stt_model"] == "openai/whisper-large-v3"
        assert status["stt_available"] is True

    @pytest.mark.parametrize("size", ["small", "tiny", "large-v3-turbo"])
    def test_local_size_name_is_never_sent_to_a_provider(self, voice_app, runtime, monkeypatch, size):
        """A leftover ``model: small`` must not become an OpenAI model id."""
        _provider_deployment(
            runtime,
            {"openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_STT_SIZE"}},
        )
        runtime.config_dict.return_value["voice"]["stt"] = {
            "provider": "openai",
            "model": size,
            "model_size": size,
        }
        monkeypatch.setenv("TEST_STT_SIZE", "sk-size")
        calls: list = []
        response = _FakeHTTPResponse(json_payload={"text": "ok"})
        monkeypatch.setattr(voice_module.httpx, "Client", _fake_httpx_client(response, calls))

        client = TestClient(voice_app)
        assert client.get("/api/voice/status").json()["stt_model"] == "whisper-1"
        assert client.post(
            "/api/voice/transcribe",
            content=create_wav_file(),
            headers={"content-type": "audio/wav"},
        ).status_code == 200
        assert calls[-1]["data"]["model"] == "whisper-1"

    def test_any_registry_provider_gets_whisper_1(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"chatgpt": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_CHATGPT_STT"}},
        )
        runtime.config_dict.return_value["voice"]["stt"] = {"provider": "chatgpt"}
        monkeypatch.setenv("TEST_CHATGPT_STT", "sk-chatgpt")

        status = TestClient(voice_app).get("/api/voice/status").json()
        assert status["stt_available"] is True
        assert status["stt_model"] == "whisper-1"
        assert status["stt_backend"] == "chatgpt"

    def test_provider_declared_only_in_the_config_document_resolves(
        self, voice_app, runtime, monkeypatch
    ):
        runtime.config_dict.return_value["providers"] = {
            "myremote": {
                "base_url": "https://speech.example.test/v1",
                "api_key_env": "TEST_MYREMOTE_KEY",
            }
        }
        runtime.config_dict.return_value["voice"]["stt"] = {"provider": "myremote"}
        monkeypatch.setenv("TEST_MYREMOTE_KEY", "sk-myremote")

        status = TestClient(voice_app).get("/api/voice/status").json()
        assert status["stt_available"] is True
        assert status["stt_model"] == "whisper-1"
        assert status["providers"]["myremote"]["has_key"] is True


class TestRemoteTtsDefaults:
    """The local default speaker (xenia) must never be sent to a provider."""

    def test_default_speaker_falls_back_to_the_provider_voice(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_TTS_DEFAULT"}},
        )
        tts = runtime.config_dict.return_value["voice"]["tts"]
        tts.update({"provider": "openai"})
        assert tts["speaker"] == "xenia"  # the shipped default stays in the document
        monkeypatch.setenv("TEST_TTS_DEFAULT", "sk-tts")
        calls: list = []
        wav = make_riff_wav(2048)
        response = _FakeHTTPResponse(content=wav, content_type="audio/wav")
        monkeypatch.setattr(voice_module.httpx, "Client", _fake_httpx_client(response, calls))

        client = TestClient(voice_app)
        status = client.get("/api/voice/status").json()
        assert status["tts_voice"] == "alloy"
        assert status["tts_model"] == "gpt-4o-mini-tts"
        assert client.post("/api/voice/synthesize", json={"text": "Привет"}).status_code == 200
        assert calls[-1]["json"]["voice"] == "alloy"
        assert calls[-1]["json"]["model"] == "gpt-4o-mini-tts"

    def test_openrouter_default_voice_and_model(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "TEST_OR_TTS"}},
        )
        runtime.config_dict.return_value["voice"]["tts"].update({"provider": "openrouter"})
        monkeypatch.setenv("TEST_OR_TTS", "sk-or")

        status = TestClient(voice_app).get("/api/voice/status").json()
        assert status["tts_voice"] == "eve"
        assert status["tts_model"] == "x-ai/grok-voice-tts-1.0"

    def test_voice_field_wins_and_speaker_alias_is_honoured(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_TTS_VOICE"}},
        )
        tts = runtime.config_dict.return_value["voice"]["tts"]
        tts.update({"provider": "openai", "voice": "nova"})
        monkeypatch.setenv("TEST_TTS_VOICE", "sk-tts")
        service = voice_app.state.test_service
        assert service.get_status()["tts_voice"] == "nova"

        # A non-default speaker is a deliberate choice and is used as the voice.
        tts.pop("voice")
        tts["speaker"] = "sage"
        assert service.get_status()["tts_voice"] == "sage"


class TestLocalVoiceSelection:
    def test_voice_field_beats_the_default_speaker(self, voice_app, runtime):
        runtime.config_dict.return_value["voice"]["tts"]["voice"] = "aidar"
        service = voice_app.state.test_service
        assert service.get_status()["tts_voice"] == "aidar"
        assert service._effective_tts(service.voice_config())["voice"] == "aidar"

    def test_speaker_alias_still_selects_the_voice(self, voice_app, runtime):
        runtime.config_dict.return_value["voice"]["tts"]["speaker"] = "baya"
        service = voice_app.state.test_service
        assert service.get_status()["tts_voice"] == "baya"

    def test_default_is_xenia(self, voice_app):
        service = voice_app.state.test_service
        assert service.get_status()["tts_voice"] == "xenia"

    def test_processor_uses_the_same_rule_and_pronunciations(self):
        import core.speech_processor as speech_processor

        assert speech_processor.SpeechProcessor._local_voice({"speaker": "xenia", "voice": "aidar"}) == "aidar"
        assert speech_processor.SpeechProcessor._local_voice({"speaker": "baya"}) == "baya"
        assert speech_processor.SpeechProcessor._local_voice({}) == "xenia"
        assert (
            speech_processor.SpeechProcessor._apply_pronunciations("Зови меня Jev.", {"Jev": "Джев"})
            == "Зови меня Джев."
        )

    def test_local_pronunciations_reach_the_synthesizer(self, voice_app, runtime, monkeypatch):
        runtime.config_dict.return_value["voice"]["tts"]["pronunciations"] = {"Jev": "Джев"}
        seen: list = []

        def synthesize(text, directory, sample_rate=24000):
            seen.append(text)
            out = Path(directory) / "windows.wav"
            out.write_bytes(make_riff_wav())
            return str(out)

        monkeypatch.setattr(voice_module.windows_speech, "available", lambda: True)
        monkeypatch.setattr(voice_module.windows_speech, "synthesize", synthesize)
        runtime.config_dict.return_value["voice"]["tts"]["backend"] = "windows"

        client = TestClient(voice_app)
        resp = client.post("/api/voice/synthesize", json={"text": "Зови меня Jev."})
        assert resp.status_code == 200
        assert seen == ["Зови меня Джев."]

    def test_model_pointing_at_a_pt_file_becomes_model_path(self, voice_app, runtime, tmp_path):
        custom = tmp_path / "custom" / "voice.pt"
        custom.parent.mkdir(parents=True, exist_ok=True)
        custom.write_bytes(b"fake")
        tts = runtime.config_dict.return_value["voice"]["tts"]
        tts.pop("model_path")
        tts["model"] = str(custom)

        service = voice_app.state.test_service
        assert service.voice_config()["tts"]["model_path"] == str(custom)


class TestProvidersStatus:
    def test_status_lists_providers_and_key_presence(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {
                "openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_PROV_KEY"},
                "openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "TEST_PROV_MISSING"},
            },
        )
        monkeypatch.setenv("TEST_PROV_KEY", "sk-yes")
        monkeypatch.delenv("TEST_PROV_MISSING", raising=False)

        providers = TestClient(voice_app).get("/api/voice/status").json()["providers"]
        assert providers["openai"] == {
            "base_url": "https://api.openai.com/v1",
            "api_key_env": "TEST_PROV_KEY",
            "has_key": True,
        }
        assert providers["openrouter"]["has_key"] is False
        assert providers["openrouter"]["api_key_env"] == "TEST_PROV_MISSING"

    def test_api_keys_list_gives_the_first_key_variable(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {
                "opencode": {
                    "base_url": "https://opencode.ai/zen/go/v1",
                    "api_keys": [{"api_key_env": "TEST_OPENCODE_KEY"}],
                }
            },
        )
        monkeypatch.setenv("TEST_OPENCODE_KEY", "sk-opencode")
        providers = TestClient(voice_app).get("/api/voice/status").json()["providers"]
        assert providers["opencode"]["api_key_env"] == "TEST_OPENCODE_KEY"
        assert providers["opencode"]["has_key"] is True

    def test_issue_names_the_missing_key_variable(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_ABSENT_KEY"}},
        )
        runtime.config_dict.return_value["voice"]["stt"] = {"provider": "openai"}
        runtime.config_dict.return_value["voice"]["tts"].update({"provider": "openai"})
        monkeypatch.delenv("TEST_ABSENT_KEY", raising=False)

        issues = " ".join(TestClient(voice_app).get("/api/voice/status").json()["issues"])
        assert "TEST_ABSENT_KEY" in issues

    def test_provider_without_base_url_is_reported_not_silently_redirected(
        self, voice_app, runtime
    ):
        runtime.config_dict.return_value["voice"]["tts"].update({"provider": "nowhere"})
        service = voice_app.state.test_service
        effective = service._effective_tts(service.voice_config())
        assert effective["url"] == ""
        assert service.get_status()["tts_available"] is False


class TestVoiceSchemaShape:
    def test_api_key_is_not_advertised_in_the_json_schema(self):
        from schemas import VoiceSttConfig, VoiceTtsConfig

        for model in (VoiceSttConfig, VoiceTtsConfig):
            assert "api_key" not in model.model_fields
            properties = model.model_json_schema()["properties"]
            assert "api_key" not in properties
            assert "api_key_env" in properties

    def test_literal_api_key_still_works_as_an_extra_field(self):
        from schemas import GridConfig

        config = GridConfig(voice={"stt": {"provider": "openai", "api_key": "sk-legacy"}})
        assert config.voice.stt.model_dump()["api_key"] == "sk-legacy"

    def test_fields_carry_descriptions_for_the_settings_ui(self):
        from schemas import VoiceSttConfig, VoiceTtsConfig

        stt = VoiceSttConfig.model_json_schema()["properties"]
        tts = VoiceTtsConfig.model_json_schema()["properties"]
        assert "providers.yaml" in stt["provider"]["description"]
        assert "faster-whisper" in stt["model"]["description"]
        assert "alloy" in tts["voice"]["description"]
        assert "providers.yaml" in tts["provider"]["description"]


class TestAutoLanguage:
    """The pane's "auto" language must reach neither engine as a literal string."""

    def test_remote_transcribe_omits_language_for_auto(self, voice_app, runtime, monkeypatch):
        _provider_deployment(
            runtime,
            {"openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "TEST_AUTO_KEY"}},
        )
        runtime.config_dict.return_value["voice"]["stt"] = {
            "provider": "openai",
            "model": "whisper-1",
            "language": "auto",
        }
        monkeypatch.setenv("TEST_AUTO_KEY", "sk-auto")
        calls: list = []
        response = _FakeHTTPResponse(json_payload={"text": "привет"})
        monkeypatch.setattr(voice_module.httpx, "Client", _fake_httpx_client(response, calls))

        resp = TestClient(voice_app).post(
            "/api/voice/transcribe",
            content=create_wav_file(),
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 200
        assert "language" not in calls[-1]["data"]

    def test_local_transcribe_turns_auto_into_no_language(self):
        import sys
        from types import SimpleNamespace

        import core.speech_processor as speech_processor

        seen = {}

        class FakeWhisperModel:
            def __init__(self, *args, **kwargs):
                pass

            def transcribe(self, path, **kwargs):
                seen.update(kwargs)
                return [], SimpleNamespace(language="ru", language_probability=0.9)

        monkeypatch_modules = {
            "faster_whisper": SimpleNamespace(WhisperModel=FakeWhisperModel)
        }
        original = sys.modules.get("faster_whisper")
        sys.modules.update(monkeypatch_modules)
        try:
            proc = speech_processor.SpeechProcessor(
                {"stt": {"language": "auto", "model_size": "small", "device": "cpu"}}
            )
            assert proc._sync_transcribe("unused.wav") == ""
        finally:
            if original is None:
                sys.modules.pop("faster_whisper", None)
            else:
                sys.modules["faster_whisper"] = original
        assert seen["language"] is None


# ─── A configured provider is an enabled setup ───────────────────────────────

class TestConfiguredProvidersCountAsEnabled:
    """``voice.enabled: false`` must not refuse a setup that really works.

    The settings page writes ``voice.stt.provider`` / ``voice.tts.provider``;
    a user who did that has asked for voice, so the routes must not answer
    403 "disabled in configuration" to their own configuration. An installed
    local engine counts the same way: a working microphone and read-aloud
    button must not stay hidden behind a config default.
    """

    def test_a_remote_stt_provider_enables_voice(self, runtime):
        runtime.config_dict.return_value["voice"]["enabled"] = False
        runtime.config_dict.return_value["voice"]["stt"]["provider"] = "openai"
        assert voice_module.VoiceService(runtime).enabled() is True
        assert voice_module.VoiceService(runtime).get_status()["enabled"] is True

    def test_a_remote_tts_provider_enables_voice(self, runtime):
        runtime.config_dict.return_value["voice"]["enabled"] = False
        runtime.config_dict.return_value["voice"]["tts"]["provider"] = "openrouter"
        assert voice_module.VoiceService(runtime).enabled() is True

    def test_a_local_provider_name_alone_does_not(self, runtime):
        runtime.config_dict.return_value["voice"]["enabled"] = False
        runtime.config_dict.return_value["voice"]["tts"]["provider"] = "silero"
        runtime.config_dict.return_value["voice"]["stt"]["provider"] = "faster-whisper"
        service = voice_module.VoiceService(runtime)
        with no_local_engine():
            assert service.enabled() is False
            assert service.get_status()["enabled"] is False
            assert "Voice features are disabled in configuration" in service.get_status()["issues"]

    def test_an_installed_local_stt_enables_voice(self, voice_app, runtime):
        runtime.config_dict.return_value["voice"]["enabled"] = False
        client = TestClient(voice_app)
        assert client.get("/api/voice/status").json()["enabled"] is True
        resp = client.post(
            "/api/voice/transcribe",
            content=create_wav_file(),
            headers={"content-type": "audio/wav"},
        )
        assert resp.status_code == 200
        assert resp.json()["text"] == "mock transcription"

    def test_an_installed_local_tts_enables_voice(self, runtime):
        runtime.config_dict.return_value["voice"]["enabled"] = False

        def only_torch(name: str) -> bool:
            return name == "torch"

        with patch.object(voice_module, "_module_available", side_effect=only_torch), patch.object(
            voice_module.windows_speech, "available", return_value=False
        ):
            service = voice_module.VoiceService(runtime)
            assert service.enabled() is True
            assert service.get_status()["enabled"] is True

    def test_the_enabled_switch_still_wins(self, runtime):
        runtime.config_dict.return_value["voice"]["enabled"] = True
        assert voice_module.VoiceService(runtime).enabled() is True
