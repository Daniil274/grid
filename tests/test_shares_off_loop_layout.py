"""Публичные проекты не держат event loop: проверяются настоящие маршруты.

Каждый запрос идёт через реальное ASGI-приложение ``web_chat.project_share_api``
и настоящее хранилище ссылок/файлы на диске (``tmp_path``). Синхронные операции
(запись/чтение JSON, SQLite-ключница, снимки чатов, дисковые вызовы) обёрнуты
обёрткой, которая спит в фоне; тикер на event loop следит за промежутками
между своими пробуждениями. Если работа осталась на loop, промежуток
становится не меньше времени сна, и тест это ловит.
"""

import asyncio
import functools
import gc
import os
import threading
import time

import httpx
import pytest

import web_chat.project_share_api as project_share_api
from tests.test_web_project_public_api import USER, build_portal
from web_chat.project_shares import (
    CONTRIBUTOR,
    build_public_project_chat_snapshot,
    project_conversation_ids,
    resolve_project_space_root,
)

#: Сколько «спит» подменённая синхронная операция и какой разрыв тикера
#: считается блокировкой event loop.
SLEEP = 0.15
BLOCKED_GAP = 0.09
TICK = 0.01


def slow(fn):
    """Настоящая функция, но спит: её вызов на loop виден тикеру."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        time.sleep(SLEEP)
        return fn(*args, **kwargs)

    return wrapper


def slow_attr(monkeypatch, target, name):
    monkeypatch.setattr(target, name, slow(getattr(target, name)))


def slow_module(monkeypatch, name):
    monkeypatch.setattr(project_share_api, name, slow(getattr(project_share_api, name)))


async def measured(call):
    """Запрос и самый длинный разрыв между тиками event loop за это время."""
    wakes = []
    stop = False

    async def ticker():
        while not stop:
            await asyncio.sleep(TICK)
            wakes.append(time.monotonic())

    started = time.monotonic()
    ticks = asyncio.create_task(ticker())
    # Пауза сборщика мусора — не блокировка event loop кодом модуля;
    # на большом процессе она может дать всплеск, не связанный с запросом.
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        answer = await call
    finally:
        if was_enabled:
            gc.enable()
        finished = time.monotonic()
        stop = True
        ticks.cancel()
        try:
            await ticks
        except asyncio.CancelledError:
            pass
    points = [started, *[w for w in wakes if w <= finished], finished]
    gap = max(b - a for a, b in zip(points, points[1:]))
    return answer, gap, finished - started


def client_of(portal):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=portal.app), base_url="http://testserver"
    )


def shared_link(portal):
    """Ссылка-публикация настоящего хранилища на диске (без таймингов)."""
    return portal.shares.publish_or_update(
        USER,
        "prj-1",
        title="Project Alpha",
        mode=CONTRIBUTOR,
        allow_uploads=True,
        allow_guest_chat=True,
        invite_code="INVITE-123",
    )


def warm_chat(portal, share):
    """Один неспешный снимок до замеров: ленивые импорты и regex уже прогреты."""
    for context_id in project_conversation_ids(portal.space, share.project_id):
        build_public_project_chat_snapshot(portal.space, context_id, share.token)


async def assert_off_loop(call, name):
    answer, gap, elapsed = await measured(call)
    assert elapsed >= SLEEP * 0.8, f"{name}: подменённая операция не вызвана ({elapsed:.3f}s)"
    assert gap < BLOCKED_GAP, f"{name}: event loop стоял {gap:.3f}s"
    return answer


# --------------------------------------------------------------------------- #
# Маршруты владельца
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_owner_routes_do_not_block_event_loop(monkeypatch, tmp_path):
    portal = build_portal(tmp_path)
    # Прогрев хранилища на отдельном проекте, чтобы в замер не попал первый
    # вызов (ленивые импорты и первое создание каталогов).
    portal.space.project_exists("prj-1")
    portal.projects.get("prj-1")
    portal.shares.state_for_project(USER, "prj-1")
    portal.shares.publish_or_update(USER, "prj-warm", title="Warm")
    portal.shares.rotate_token(USER, "prj-warm")
    portal.shares.revoke_project(USER, "prj-warm")
    monkeypatch.setattr(portal.space, "project_exists", slow(portal.space.project_exists))
    for name in (
        "state_for_project",
        "find",
        "publish_or_update",
        "rotate_token",
        "revoke_project",
    ):
        slow_attr(monkeypatch, portal.shares, name)
    slow_attr(monkeypatch, portal.projects, "get")

    async with client_of(portal) as client:
        state = await assert_off_loop(
            client.get("/api/projects/prj-1/share"), "share_state"
        )
        assert state.status_code == 200 and state.json() == {"shared": False}

        published = await assert_off_loop(
            client.post(
                "/api/projects/prj-1/share",
                json={
                    "mode": CONTRIBUTOR,
                    "allow_uploads": True,
                    "allow_guest_chat": True,
                    "invite_code": "INVITE-123",
                },
            ),
            "publish_share",
        )
        assert published.status_code == 200, published.text
        token = published.json()["token"]

        rotated = await assert_off_loop(
            client.post("/api/projects/prj-1/share", json={"rotate": True}),
            "publish_share(rotate)",
        )
        assert rotated.status_code == 200, rotated.text
        assert rotated.json()["token"] != token

        revoked = await assert_off_loop(
            client.delete("/api/projects/prj-1/share"), "revoke_share"
        )
        assert revoked.status_code == 200 and revoked.json() == {"shared": False, "removed": True}


# --------------------------------------------------------------------------- #
# Публичный портал
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_public_portal_does_not_block_event_loop(monkeypatch, tmp_path):
    portal = build_portal(tmp_path)
    share = shared_link(portal)
    warm_chat(portal, share)
    root = resolve_project_space_root(portal.space, share.project_id)
    (root / "hello.bin").write_bytes(b"public bytes")

    # Хранилище ссылок (JSON/ключница): каждое чтение и выдача гостя.
    for name in ("get", "authenticate_guest", "verify_invite_and_mint_guest"):
        slow_attr(monkeypatch, portal.shares, name)
    # Диск и снимки чатов: всё, что обработчики выносят в поток.
    for name in (
        "resolve_project_space_root",
        "list_folder",
        "_make_folders",
        "open_in_workspace",
        "_public_media",
        "file_response",
        "probe_mp4_fd",
        "project_conversation_ids",
        "build_public_project_chat_snapshot",
    ):
        slow_module(monkeypatch, name)
    for name in (
        "conversations_by_project",
    ):
        slow_attr(monkeypatch, portal.space, name)
    for name in (
        "start_new_context",
        "update_context_metadata",
        "append_message_to",
        "conversation_view",
    ):
        slow_attr(monkeypatch, portal.conversations, name)

    token = share.token
    base = f"/api/public/projects/{token}"
    async with client_of(portal) as client:
        page = await assert_off_loop(client.get(f"/p/{token}"), "project_portal")
        assert page.status_code == 200

        joined = await assert_off_loop(
            client.post(
                f"{base}/join",
                json={"display_name": "Alice", "invite_code": "INVITE-123"},
            ),
            "join_project",
        )
        assert joined.status_code == 200, joined.text
        guest = joined.json()["guest_token"]
        auth = {"X-Grid-Guest-Token": guest}

        meta = await assert_off_loop(client.get(base), "project_metadata")
        assert meta.status_code == 200 and meta.json()["chats"]

        chats = await assert_off_loop(client.get(f"{base}/chats"), "project_chats")
        assert chats.status_code == 200 and chats.json()["count"] == 1

        chat = await assert_off_loop(
            client.get(f"{base}/chats/ctx-1"), "project_chat"
        )
        assert chat.status_code == 200 and chat.json()["context_id"] == "ctx-1"

        topic = await assert_off_loop(
            client.post(
                f"{base}/chats",
                json={"title": "Guest topic", "content": "hello from a guest"},
                headers=auth,
            ),
            "create_topic",
        )
        assert topic.status_code == 201, topic.text

        message = await assert_off_loop(
            client.post(
                f"{base}/chats/ctx-1/messages",
                json={"content": "one more word"},
                headers=auth,
            ),
            "guest_message",
        )
        assert message.status_code == 201, message.text

        listing = await assert_off_loop(client.get(f"{base}/files"), "project_files")
        assert listing.status_code == 200
        assert any(entry["name"] == "hello.bin" for entry in listing.json()["entries"])

        folder = await assert_off_loop(
            client.post(f"{base}/files/mkdir", json={"path": "docs/notes"}, headers=auth),
            "make_project_folder",
        )
        assert folder.status_code == 201 and folder.json()["path"] == "docs/notes"

        served = await assert_off_loop(
            client.get(f"{base}/files/hello.bin"), "project_file"
        )
        assert served.status_code == 200 and served.content == b"public bytes"

        probe = await assert_off_loop(
            client.get(f"{base}/media-probe/hello.bin"), "project_media_probe"
        )
        # Не MP4 — ожидаемый отказ после настоящего probe_mp4_fd.
        assert probe.status_code == 415


# --------------------------------------------------------------------------- #
# Зависимость загрузчика: ссылка, гость и корень проекта
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_upload_dependency_does_not_block_event_loop(monkeypatch, tmp_path):
    portal = build_portal(tmp_path)
    share = shared_link(portal)
    warm_chat(portal, share)
    resolve_project_space_root(portal.space, share.project_id)
    monkeypatch.setattr(portal.shares, "get", slow(portal.shares.get))
    slow_attr(monkeypatch, portal.shares, "authenticate_guest")
    slow_module(monkeypatch, "resolve_project_space_root")
    slow_module(monkeypatch, "target_for_root")
    slow_module(monkeypatch, "_make_folders")

    token = share.token
    base = f"/api/public/projects/{token}/uploads/sessions"
    async with client_of(portal) as client:
        joined = await client.post(
            f"{base.rsplit('/uploads', 1)[0]}/join",
            json={"display_name": "Alice", "invite_code": "INVITE-123"},
        )
        assert joined.status_code == 200, joined.text
        auth = {"X-Grid-Guest-Token": joined.json()["guest_token"]}

        started = await assert_off_loop(
            client.post(
                base,
                json={
                    "filename": "note.bin",
                    "size": 4,
                    "fingerprint": "fp-note",
                    "dir": "reports/q1",
                },
                headers=auth,
            ),
            "upload_open_session",
        )
        assert started.status_code == 201, started.text
        assert started.json()["created"] is True and started.json()["session_id"]


# --------------------------------------------------------------------------- #
# Отмена во время thread I/O: дескрипторы и уборка после завершения потока
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_cancelled_public_file_closes_fd_after_worker_finishes(
    monkeypatch, tmp_path
):
    portal = build_portal(tmp_path)
    share = shared_link(portal)
    root = resolve_project_space_root(portal.space, share.project_id)
    (root / "hello.bin").write_bytes(b"public bytes")
    started = threading.Event()
    release = threading.Event()
    captured = {}
    closed_on = []
    orig_response = project_share_api.file_response
    orig_close = project_share_api._close_response

    def blocking_response(*args, **kwargs):
        captured["fd"] = args[0]
        started.set()
        assert release.wait(5)
        return orig_response(*args, **kwargs)

    def recording_close(response):
        closed_on.append(threading.get_ident())
        orig_close(response)

    monkeypatch.setattr(project_share_api, "file_response", blocking_response)
    monkeypatch.setattr(project_share_api, "_close_response", recording_close)

    async with client_of(portal) as client:
        task = asyncio.create_task(
            client.get(f"/api/public/projects/{share.token}/files/hello.bin")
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
    assert closed_on and all(
        ident != threading.get_ident() for ident in closed_on
    )


@pytest.mark.asyncio
async def test_cancelled_public_media_probe_waits_for_probe_then_closes_fd(
    monkeypatch, tmp_path
):
    portal = build_portal(tmp_path)
    share = shared_link(portal)
    root = resolve_project_space_root(portal.space, share.project_id)
    (root / "hello.bin").write_bytes(b"not-mp4" * 100)
    started = threading.Event()
    release = threading.Event()
    events = []
    captured = {}
    orig_probe = project_share_api.probe_mp4_fd
    orig_close_fd = project_share_api._close_fd_quiet

    def blocking_probe(fd, size):
        captured["fd"] = fd
        events.append("probe_start")
        started.set()
        assert release.wait(5)
        try:
            return orig_probe(fd, size)
        finally:
            events.append("probe_end")

    def recording_close(fd):
        events.append("close")
        orig_close_fd(fd)

    monkeypatch.setattr(project_share_api, "probe_mp4_fd", blocking_probe)
    monkeypatch.setattr(project_share_api, "_close_fd_quiet", recording_close)

    async with client_of(portal) as client:
        task = asyncio.create_task(
            client.get(f"/api/public/projects/{share.token}/media-probe/hello.bin")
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

    assert events == ["probe_start", "probe_end", "close"]
    with pytest.raises(OSError):
        os.fstat(captured["fd"])
