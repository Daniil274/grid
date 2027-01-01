"""Файловые роуты и загрузки не держат дисковый I/O на event loop."""

import asyncio
import os
import pathlib
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import APIRouter, FastAPI, Request

from schemas.schemas import UploadsPolicy
from web_chat.files import chunked_uploads as chunked_mod
from web_chat.files import uploads as uploads_mod
from web_chat.media import media_response as media_mod


async def measure_ticks(coro):
    """Выполнить *coro*, считая тики соседней задачи (признак свободного loop)."""
    ticks = 0
    done = False

    async def ticker():
        nonlocal ticks
        while not done:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        result = await coro
    finally:
        done = True
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    return result, ticks


def record(seen, label, loop_thread, delay=0.02):
    seen.append((label, threading.get_ident()))
    if threading.get_ident() == loop_thread:
        pytest.fail(f"{label} выполнился на event loop")
    time.sleep(delay)


def assert_all_off_loop(seen, loop_thread, required):
    labels = {label for label, _ in seen}
    assert required <= labels, (required, labels)
    assert all(ident != loop_thread for _, ident in seen), seen


async def test_upload_download_and_probe_run_file_io_off_event_loop(tmp_path, monkeypatch):
    loop_thread = threading.get_ident()
    workspace = tmp_path / "alice"
    workspace.mkdir()
    seen = []

    limits = UploadsPolicy(max_file_mb=2, max_files=3, quota_mb=8)

    async def space(request: Request):
        return SimpleNamespace(workspace_path=workspace)

    api = APIRouter()
    uploads_mod.register_upload_routes(api, space, lambda: limits)
    app = FastAPI()
    app.include_router(api)

    orig_init = uploads_mod.Uploads.__init__
    orig_close = uploads_mod.Uploads.close if hasattr(uploads_mod.Uploads, "close") else None
    orig_used = uploads_mod.Uploads.used_bytes
    orig_names = uploads_mod.Uploads.names
    orig_create = uploads_mod.Uploads.create
    orig_write = uploads_mod._write_all_fd
    orig_keep = uploads_mod.keep_ownership
    orig_open = uploads_mod.open_in_workspace
    orig_inline = uploads_mod.inline_media
    orig_response = uploads_mod.file_response
    orig_probe = uploads_mod.probe_mp4_fd
    orig_media_close = media_mod._close

    def slow_init(self, ws, folder=None):
        record(seen, "Uploads.__init__", loop_thread)
        return orig_init(self, ws, folder)

    def slow_used(self):
        record(seen, "used_bytes", loop_thread)
        return orig_used(self)

    def slow_names(self):
        record(seen, "names", loop_thread)
        return orig_names(self)

    def slow_create(self, name):
        record(seen, "create", loop_thread)
        return orig_create(self, name)

    def slow_write(fd, data):
        record(seen, "write", loop_thread, 0.03)
        return orig_write(fd, data)

    def slow_keep(ws, fd):
        record(seen, "keep_ownership", loop_thread)
        return orig_keep(ws, fd)

    def slow_open(ws, relative):
        record(seen, "open_in_workspace", loop_thread)
        return orig_open(ws, relative)

    def slow_inline(fd, name):
        record(seen, "inline_media", loop_thread)
        return orig_inline(fd, name)

    def slow_response(*args, **kwargs):
        record(seen, "file_response", loop_thread)
        return orig_response(*args, **kwargs)

    def slow_probe(fd, size):
        record(seen, "probe_mp4_fd", loop_thread, 0.03)
        return orig_probe(fd, size)

    def slow_media_close(fd):
        record(seen, "media_close", loop_thread)
        return orig_media_close(fd)

    def slow_close(self):
        if orig_close is None:
            media_mod._close(self._fd)
            self._fd = None
            return
        record(seen, "Uploads.close", loop_thread)
        return orig_close(self)

    monkeypatch.setattr(uploads_mod.Uploads, "__init__", slow_init)
    monkeypatch.setattr(uploads_mod.Uploads, "close", slow_close)
    monkeypatch.setattr(uploads_mod.Uploads, "used_bytes", slow_used)
    monkeypatch.setattr(uploads_mod.Uploads, "names", slow_names)
    monkeypatch.setattr(uploads_mod.Uploads, "create", slow_create)
    monkeypatch.setattr(uploads_mod, "_write_all_fd", slow_write)
    monkeypatch.setattr(uploads_mod, "keep_ownership", slow_keep)
    monkeypatch.setattr(uploads_mod, "open_in_workspace", slow_open)
    monkeypatch.setattr(uploads_mod, "inline_media", slow_inline)
    monkeypatch.setattr(uploads_mod, "file_response", slow_response)
    monkeypatch.setattr(uploads_mod, "probe_mp4_fd", slow_probe)
    monkeypatch.setattr(media_mod, "_close", slow_media_close)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        payload = b"x" * 200_000
        response, ticks = await measure_ticks(
            client.post(
                "/api/workspace/uploads",
                files={"files": ("data.bin", payload, "application/octet-stream")},
            )
        )
        assert response.status_code == 200, response.text
        assert (workspace / "uploads" / "data.bin").read_bytes() == payload
        assert ticks >= 3
        assert_all_off_loop(
            seen,
            loop_thread,
            {
                "Uploads.__init__",
                "used_bytes",
                "names",
                "create",
                "write",
                "keep_ownership",
                "Uploads.close",
            },
        )

        seen.clear()
        response, ticks = await measure_ticks(
            client.get("/api/workspace/files/uploads/data.bin?inline=1")
        )
        assert response.status_code == 200
        assert response.content == payload
        assert ticks >= 2
        assert_all_off_loop(
            seen,
            loop_thread,
            {"open_in_workspace", "inline_media", "file_response", "media_close"},
        )

        seen.clear()
        response, ticks = await measure_ticks(
            client.get("/api/workspace/media-probe/uploads/data.bin")
        )
        assert response.status_code == 415
        assert ticks >= 1
        assert_all_off_loop(
            seen, loop_thread, {"open_in_workspace", "probe_mp4_fd"}
        )


async def test_chunked_upload_routes_resolve_targets_off_event_loop(tmp_path):
    loop_thread = threading.get_ident()
    workspace = tmp_path / "alice"
    workspace.mkdir()
    seen = []

    limits = UploadsPolicy(
        max_file_mb=64,
        max_files=3,
        quota_mb=8,
        chunk_size_mb=1,
        session_ttl_hours=48,
    )

    def slow_resolve(space, context, directory):
        record(seen, "target", loop_thread, 0.03)
        return chunked_mod.target_for_root(workspace, directory)

    store = chunked_mod.UploadSessionStore(lambda: limits)

    async def space(request: Request):
        return SimpleNamespace(workspace_path=workspace)

    api = APIRouter()
    api.include_router(
        chunked_mod.create_chunked_uploads_router(
            store, lambda: limits, current_space=space, resolve=slow_resolve
        )
    )
    app = FastAPI()
    app.include_router(api)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async def sequence():
            started = await client.post(
                "/api/workspace/uploads/sessions",
                json={"filename": "a.bin", "size": 3, "fingerprint": "fp-1"},
            )
            assert started.status_code == 201, started.text
            session_id = started.json()["session_id"]
            assert (await client.head(f"/api/workspace/uploads/sessions/{session_id}")).status_code == 200
            assert (await client.get(f"/api/workspace/uploads/sessions/{session_id}")).status_code == 200
            assert (
                await client.put(
                    f"/api/workspace/uploads/sessions/{session_id}/chunks/0",
                    content=b"abc",
                )
            ).status_code == 200
            assert (
                await client.post(f"/api/workspace/uploads/sessions/{session_id}/complete")
            ).status_code == 200
            second = await client.post(
                "/api/workspace/uploads/sessions",
                json={"filename": "b.bin", "size": 0, "fingerprint": "fp-2"},
            )
            assert second.status_code == 201
            assert (
                await client.delete(
                    f"/api/workspace/uploads/sessions/{second.json()['session_id']}"
                )
            ).status_code == 204

        _, ticks = await measure_ticks(sequence())

    assert (workspace / "uploads" / "a.bin").read_bytes() == b"abc"
    assert len(seen) == 7
    assert ticks >= 3
    assert_all_off_loop(seen, loop_thread, {"target"})


async def test_cancelled_save_upload_closes_fd_and_removes_partial_file(
    tmp_path, monkeypatch
):
    loop_thread = threading.get_ident()
    workspace = tmp_path / "alice"
    workspace.mkdir()
    created_fds = []
    closed_on = []
    orig_create = uploads_mod.Uploads.create
    orig_close_quiet = uploads_mod._close_fd_quiet

    def record_create(self, name):
        fd = orig_create(self, name)
        created_fds.append(fd)
        return fd

    def record_close(fd):
        closed_on.append(threading.get_ident())
        orig_close_quiet(fd)

    monkeypatch.setattr(uploads_mod.Uploads, "create", record_create)
    monkeypatch.setattr(uploads_mod, "_close_fd_quiet", record_close)

    class CancellingUpload:
        filename = "cancel.bin"
        content_type = "application/octet-stream"

        def __init__(self):
            self.reads = 0

        async def read(self, size):
            self.reads += 1
            if self.reads == 1:
                return b"partial"
            raise asyncio.CancelledError()

    uploads = uploads_mod.Uploads(workspace)
    try:
        with pytest.raises(asyncio.CancelledError):
            await uploads_mod.save_upload(
                workspace,
                CancellingUpload(),
                uploads,
                max_bytes=1024,
                quota_bytes=1024 * 1024,
            )
    finally:
        uploads.close()

    assert created_fds
    with pytest.raises(OSError):
        os.fstat(created_fds[0])
    assert closed_on and all(ident != loop_thread for ident in closed_on)
    assert not (workspace / "uploads" / "cancel.bin").exists()


async def test_cancelled_media_response_closes_fd_off_event_loop(tmp_path, monkeypatch):
    loop_thread = threading.get_ident()
    target = tmp_path / "blob.bin"
    target.write_bytes(b"hello")
    fd = os.open(target, os.O_RDONLY)
    seen = []
    orig_close = media_mod._close

    def slow_close(descriptor):
        record(seen, "media_close", loop_thread)
        return orig_close(descriptor)

    monkeypatch.setattr(media_mod, "_close", slow_close)
    response = media_mod.MediaFileResponse(
        fd, length=5, headers={"Content-Length": "5", "Accept-Ranges": "bytes"}
    )

    async def send(message):
        if message["type"] == "http.response.body" and message.get("more_body"):
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await response({"type": "http"}, None, send)

    assert_all_off_loop(seen, loop_thread, {"media_close"})
    with pytest.raises(OSError):
        os.fstat(fd)


async def test_cancelled_save_upload_during_prepare_waits_and_cleans(
    tmp_path, monkeypatch
):
    loop_thread = threading.get_ident()
    workspace = tmp_path / "alice"
    workspace.mkdir()
    started = threading.Event()
    release = threading.Event()
    created_fds = []
    closed_on = []
    orig_create = uploads_mod.Uploads.create
    orig_close_quiet = uploads_mod._close_fd_quiet

    def slow_create(self, name):
        fd = orig_create(self, name)
        created_fds.append(fd)
        started.set()
        assert release.wait(5)
        return fd

    def record_close(fd):
        closed_on.append(threading.get_ident())
        orig_close_quiet(fd)

    monkeypatch.setattr(uploads_mod.Uploads, "create", slow_create)
    monkeypatch.setattr(uploads_mod, "_close_fd_quiet", record_close)

    class NeverRead:
        filename = "cancelled.bin"
        content_type = "application/octet-stream"

        async def read(self, size):
            raise AssertionError("read must not start after cancellation")

    uploads = uploads_mod.Uploads(workspace)
    try:
        task = asyncio.create_task(
            uploads_mod.save_upload(
                workspace,
                NeverRead(),
                uploads,
                max_bytes=1024,
                quota_bytes=1024 * 1024,
            )
        )
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        task.cancel()
        await asyncio.sleep(0.05)
        # Отмена не должна закрывать/удалять, пока поток ещё создаёт файл.
        assert not task.done()
        assert created_fds and os.fstat(created_fds[0]).st_mode
        assert (workspace / "uploads" / "cancelled.bin").exists()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        uploads.close()

    with pytest.raises(OSError):
        os.fstat(created_fds[0])
    assert closed_on and all(ident != loop_thread for ident in closed_on)
    assert not (workspace / "uploads" / "cancelled.bin").exists()


async def test_cancelled_save_upload_during_write_waits_then_cleans(
    tmp_path, monkeypatch
):
    loop_thread = threading.get_ident()
    workspace = tmp_path / "alice"
    workspace.mkdir()
    started = threading.Event()
    release = threading.Event()
    events = []
    created_fds = []
    orig_create = uploads_mod.Uploads.create
    orig_write = uploads_mod._write_all_fd
    orig_close_quiet = uploads_mod._close_fd_quiet

    def record_create(self, name):
        fd = orig_create(self, name)
        created_fds.append(fd)
        return fd

    def blocking_write(fd, data):
        events.append("write_start")
        started.set()
        assert release.wait(5)
        orig_write(fd, data)
        events.append("write_end")

    def record_close(fd):
        events.append(("close", threading.get_ident()))
        orig_close_quiet(fd)

    monkeypatch.setattr(uploads_mod.Uploads, "create", record_create)
    monkeypatch.setattr(uploads_mod, "_write_all_fd", blocking_write)
    monkeypatch.setattr(uploads_mod, "_close_fd_quiet", record_close)

    class OneChunk:
        filename = "partial.bin"
        content_type = "application/octet-stream"

        def __init__(self):
            self.reads = 0

        async def read(self, size):
            self.reads += 1
            if self.reads == 1:
                return b"partial"
            raise asyncio.CancelledError()

    uploads = uploads_mod.Uploads(workspace)
    try:
        task = asyncio.create_task(
            uploads_mod.save_upload(
                workspace,
                OneChunk(),
                uploads,
                max_bytes=1024,
                quota_bytes=1024 * 1024,
            )
        )
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        release.set()
        # Вторая порция read() поднимает CancelledError уже после записи.
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        uploads.close()

    assert events[0] == "write_start"
    assert events[1] == "write_end"
    close_event = next(e for e in events if isinstance(e, tuple) and e[0] == "close")
    assert close_event[1] != loop_thread
    with pytest.raises(OSError):
        os.fstat(created_fds[0])
    assert not (workspace / "uploads" / "partial.bin").exists()


async def test_cancelled_download_route_closes_response_fd_off_loop(
    tmp_path, monkeypatch
):
    loop_thread = threading.get_ident()
    workspace = tmp_path / "alice"
    workspace.mkdir()
    (workspace / "x.bin").write_bytes(b"hello")
    started = threading.Event()
    release = threading.Event()
    captured = {}
    closed_on = []
    orig_response = uploads_mod.file_response
    orig_media_close = media_mod._close

    def blocking_response(*args, **kwargs):
        captured["fd"] = args[0]
        started.set()
        assert release.wait(5)
        return orig_response(*args, **kwargs)

    def record_media_close(fd):
        closed_on.append(threading.get_ident())
        orig_media_close(fd)

    monkeypatch.setattr(uploads_mod, "file_response", blocking_response)
    monkeypatch.setattr(media_mod, "_close", record_media_close)

    limits = UploadsPolicy(max_file_mb=2, max_files=3, quota_mb=8)

    async def space(request: Request):
        return SimpleNamespace(workspace_path=workspace)

    api = APIRouter()
    uploads_mod.register_upload_routes(api, space, lambda: limits)
    app = FastAPI()
    app.include_router(api)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.get("/api/workspace/files/x.bin?inline=1")
        )
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    with pytest.raises(OSError):
        os.fstat(captured["fd"])
    assert closed_on and all(ident != loop_thread for ident in closed_on)


async def test_cancelled_chunked_open_waits_for_worker_thread(tmp_path, monkeypatch):
    workspace = tmp_path / "alice"
    workspace.mkdir()
    started = threading.Event()
    release = threading.Event()

    def blocking_resolve(space, context, directory):
        started.set()
        assert release.wait(5)
        return chunked_mod.target_for_root(workspace, directory)

    limits = UploadsPolicy(
        max_file_mb=64,
        max_files=3,
        quota_mb=8,
        chunk_size_mb=1,
        session_ttl_hours=48,
    )
    store = chunked_mod.UploadSessionStore(lambda: limits)

    async def space(request: Request):
        return SimpleNamespace(workspace_path=workspace)

    api = APIRouter()
    api.include_router(
        chunked_mod.create_chunked_uploads_router(
            store, lambda: limits, current_space=space, resolve=blocking_resolve
        )
    )
    app = FastAPI()
    app.include_router(api)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.post(
                "/api/workspace/uploads/sessions",
                json={"filename": "a.bin", "size": 0, "fingerprint": "fp"},
            )
        )
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    # Поток доделал операцию и закрыл свои дескрипторы; отмена не оставила
    # открытых fd внутри workspace (сама сессия — расходник с TTL).
    leaked = []
    fd_dir = pathlib.Path("/proc/self/fd")
    if fd_dir.is_dir():
        for entry in fd_dir.iterdir():
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if str(workspace) in target:
                leaked.append(target)
    assert not leaked, leaked
