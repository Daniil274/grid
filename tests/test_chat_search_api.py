"""HTTP-тесты поиска по чатам: изоляция пользователей, guest/admin, фильтры,
удаление, fallback, rate limit, таймаут и метрики пространства."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests.test_web_space import MINIMAL_CONFIG
from web_chat.deployment import Deployment
from web_chat.identity import User
from web_chat.search.service import RateLimitError
from web_chat.server import WebChatServer
from web_chat.space import SpaceLayout, UserSpace
from web_chat.spaces import SpacePool


SAME_SITE = {"Origin": "http://testserver"}


@pytest.fixture
def search_server(tmp_path: Path):
    """Настоящий WebChatServer с тремя пользователями и общим конфигом."""
    config = tmp_path / "config.yaml"
    config.write_text(MINIMAL_CONFIG, encoding="utf-8")
    deployment = Deployment(config_path=str(config), routing_path=None)
    built: Dict[str, UserSpace] = {}

    def build(user_id: str) -> UserSpace:
        if user_id not in built:
            root = tmp_path / "users" / user_id
            built[user_id] = UserSpace(
                deployment, user_id=user_id, layout=SpaceLayout.under(root)
            )
        return built[user_id]

    async def identify(connection):
        name = connection.headers.get("X-Test-User")
        if name not in ("alice", "bob", "admin"):
            raise HTTPException(status_code=401, detail="неизвестный пользователь")
        return User(id=name, username=name, role="admin" if name == "admin" else "user")

    server = WebChatServer(
        deployment,
        SpacePool(build),
        identify=identify,
        warm_user=None,
        trusted_hosts=("testserver",),
    )
    client = TestClient(server.app)
    try:
        yield client, built, build
    finally:
        client.close()
        for space in built.values():
            search = getattr(space, "search", None)
            if search is not None:
                try:
                    search.close()
                except Exception:
                    pass
            try:
                space.conversations.close()
            except Exception:
                pass


def add_chat(
    space: UserSpace,
    messages: List[Dict[str, str]],
    *,
    title: str = "",
    project_id: Optional[str] = None,
    agent_key: Optional[str] = None,
) -> str:
    """Создать чат в пространстве, сохранить и дождаться индексации."""
    manager = space.context_manager()
    context_id = manager.start_new_context()
    updates: Dict[str, Any] = {}
    if title:
        updates["title"] = title
    if project_id:
        updates["project_id"] = project_id
    if agent_key:
        updates["agent_key"] = agent_key
    if updates:
        manager.update_context_metadata(context_id, updates)
    for message in messages:
        manager.append_message_to(context_id, message.get("role", "user"), message["content"])
    manager.save(strict=True)
    assert space.search is not None
    assert space.search.indexer.wait_idle(5.0)
    return context_id


def search(client: TestClient, headers: Dict[str, str], **params: Any):
    return client.get("/api/chat/search", params=params, headers=headers)


# -- базовая авторизация, изоляция, guest/admin ------------------------------------
def test_identity_is_required_and_users_are_isolated(search_server):
    client, built, build = search_server
    alice = build("alice")
    bob = build("bob")
    admin = build("admin")
    alice_chat = add_chat(alice, [{"content": "секрет алисы про кошек"}], title="Алиса")
    bob_chat = add_chat(bob, [{"content": "заметка боба про docker"}], title="Боб")
    admin_chat = add_chat(admin, [{"content": "админский чат про кошек"}], title="Админ")
    alice_project = alice.project_store.create("Проект Алисы")

    # Без идентичности — 401, гость (без сессии) — 401, данные не видны.
    assert search(client, {}, q="кошек").status_code == 401
    assert search(client, {"X-Test-User": "guest"}, q="кошек").status_code == 401

    al = {"X-Test-User": "alice"}
    bo = {"X-Test-User": "bob"}
    ad = {"X-Test-User": "admin"}

    result_alice = search(client, al, q="кошек")
    assert result_alice.status_code == 200, result_alice.text
    payload = result_alice.json()
    assert payload["query"] == "кошек"
    assert payload["degraded"] is False
    assert [r["context_id"] for r in payload["results"]] == [alice_chat]
    first = payload["results"][0]
    assert set(first) >= {
        "context_id", "root_id", "message_id", "role", "title", "project_id",
        "agent_key", "updated_at", "timestamp", "score", "match", "snippet", "truncated",
    }
    assert first["title"] == "Алиса"
    assert first["snippet"]["text"] and first["snippet"]["highlights"]

    # Чужой user_id в параметрах не помогает: поиск всё равно по своему space.
    spoof = search(client, bo, q="кошек", user_id="alice")
    assert spoof.status_code == 200
    assert spoof.json()["results"] == []
    bob_result = search(client, bo, q="docker")
    assert [r["context_id"] for r in bob_result.json()["results"]] == [bob_chat]

    # Фильтр по чужому/несуществующему проекту — 404, без утечки.
    own_project = search(client, al, q="кошек", project_id=alice_project.id)
    assert own_project.status_code == 200, own_project.text
    # Свой проект валиден, но чат без проекта в выдачу по нему не попадает.
    assert own_project.json()["results"] == []
    assert search(client, bo, q="кошек", project_id=alice_project.id).status_code == 404
    assert search(client, bo, q="docker", project_id="prj-does-not-exist").status_code == 404

    # Админ видит только свой space, а не чужие чаты.
    admin_result = search(client, ad, q="кошек")
    assert [r["context_id"] for r in admin_result.json()["results"]] == [admin_chat]
    assert search(client, ad, q="кошек", project_id=alice_project.id).status_code == 404
    assert search(client, ad, q="секрет алисы").json()["results"] == []


# -- валидация параметров -----------------------------------------------------------
def test_validation_errors_and_empty_query(search_server):
    client, _, build = search_server
    alice = build("alice")
    add_chat(alice, [{"content": "кошки и собаки"}], title="Животные")
    al = {"X-Test-User": "alice"}

    empty = search(client, al, q="")
    assert empty.status_code == 200
    assert empty.json()["results"] == []
    assert empty.json()["degraded"] is False
    assert search(client, al, q="   ").json()["results"] == []

    assert search(client, al, q="x" * 513).status_code == 400
    assert search(client, al, q="x" * 512).status_code == 200
    assert search(client, al, q="кошки", limit=0).status_code == 400
    assert search(client, al, q="кошки", limit=51).status_code == 400
    assert search(client, al, q="кошки", offset=-1).status_code == 400
    assert search(client, al, q="кошки", offset=201).status_code == 400
    assert search(client, al, q="кошки", mode="semantic").status_code == 400
    assert search(client, al, q="кошки", role="system").status_code == 400
    assert search(client, al, q="кошки", **{"from": "not-a-date"}).status_code == 400
    assert search(client, al, q="кошки", **{"to": "2026-13-99"}).status_code == 400
    assert search(
        client, al, q="кошки", **{"from": "2026-02-01", "to": "2026-01-01"}
    ).status_code == 400
    assert search(client, al, q="кошки", project_id="prj-nope").status_code == 404


# -- фильтры, подпроекты, роль, пагинация ------------------------------------------
def test_project_tree_filters_role_and_pagination(search_server):
    client, _, build = search_server
    alice = build("alice")
    al = {"X-Test-User": "alice"}
    parent = alice.project_store.create("Родитель")
    child = alice.project_store.create("Ребёнок", parent_id=parent.id)
    other = alice.project_store.create("Другой")

    chat_parent = add_chat(
        alice,
        [{"content": "общий маркер альфа"}, {"role": "assistant", "content": "ответ альфа"}],
        title="В родителе", project_id=parent.id, agent_key="coder",
    )
    chat_child = add_chat(
        alice,
        [{"content": "общий маркер бета"}],
        title="В ребёнке", project_id=child.id, agent_key="coder",
    )
    chat_other = add_chat(
        alice,
        [{"content": "общий маркер гамма"}],
        title="В другом", project_id=other.id, agent_key="home",
    )

    # Родитель включает подпроект.
    in_parent = search(client, al, q="маркер", project_id=parent.id, limit=10)
    assert in_parent.status_code == 200
    ids = {r["context_id"] for r in in_parent.json()["results"]}
    assert ids == {chat_parent, chat_child}
    in_child = search(client, al, q="маркер", project_id=child.id)
    assert {r["context_id"] for r in in_child.json()["results"]} == {chat_child}
    in_other = search(client, al, q="маркер", project_id=other.id)
    assert {r["context_id"] for r in in_other.json()["results"]} == {chat_other}

    # Фильтр агента.
    by_agent = search(client, al, q="маркер", agent_key="home")
    assert {r["context_id"] for r in by_agent.json()["results"]} == {chat_other}

    # Фильтр роли возвращает якорь assistant и только подходящий чанк.
    assistant = search(client, al, q="альфа", role="assistant")
    assert assistant.status_code == 200
    assert assistant.json()["results"]
    assert all(r["role"] == "assistant" for r in assistant.json()["results"])

    # Даты: будущее from не находит, прошлое to находит.
    assert search(client, al, q="маркер", **{"from": "2999-01-01"}).json()["results"] == []
    assert search(client, al, q="маркер", **{"to": "2999-01-01"}).json()["results"]

    # Пагинация по одному результату.
    page1 = search(client, al, q="маркер", limit=1, offset=0).json()
    assert len(page1["results"]) == 1
    assert page1["next_offset"] == 1
    page2 = search(client, al, q="маркер", limit=1, offset=1).json()
    assert len(page2["results"]) == 1
    assert page2["results"][0]["context_id"] != page1["results"][0]["context_id"]
    assert page2["next_offset"] == 2
    page3 = search(client, al, q="маркер", limit=1, offset=2).json()
    assert len(page3["results"]) == 1
    assert page3["next_offset"] is None


# -- удаление -----------------------------------------------------------------------
def test_delete_hides_chat_immediately_and_removes_other_users_unaffected(search_server):
    client, built, build = search_server
    alice = build("alice")
    bob = build("bob")
    al = {"X-Test-User": "alice"}
    bo = {"X-Test-User": "bob"}
    alice_chat = add_chat(alice, [{"content": "удаляемый секрет"}])
    bob_chat = add_chat(bob, [{"content": "удаляемый секрет боба"}])
    assert search(client, al, q="удаляемый").status_code == 200
    assert search(client, al, q="удаляемый").json()["results"]

    deleted = client.delete(
        f"/api/chat/conversations/{alice_chat}", headers={**al, **SAME_SITE}
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True

    # Сразу после удаления поиск пуст, tombstone стоит.
    assert search(client, al, q="удаляемый").json()["results"] == []
    assert alice.search.store.is_tombstoned(alice_chat)
    # У боба тот же запрос всё ещё находит свой чат.
    found_bob = search(client, bo, q="удаляемый").json()["results"]
    assert [r["context_id"] for r in found_bob] == [bob_chat]


# -- fallback, rate limit, timeout --------------------------------------------------
def test_fallback_when_index_unavailable(search_server, monkeypatch):
    client, _, build = search_server
    alice = build("alice")
    al = {"X-Test-User": "alice"}
    add_chat(alice, [{"content": "кошки из каталога"}])
    # Строка каталога пишется при вытеснении/закрытии чата; фиксируем её,
    # как если бы пространство уже перечитывалось после рестарта.
    alice.conversations._index_catalog()

    monkeypatch.setattr(alice, "search", None)
    response = search(client, al, q="кошки")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["degraded"] is True
    assert payload["degraded_reason"] == "index_unavailable"
    assert payload["results"]
    assert payload["results"][0]["context_id"]
    assert payload["results"][0]["snippet"]["text"]
    # Фильтры работают и в фолбэке без индекса.
    assert search(client, al, q="кошки", role="assistant").json()["results"] == []
    assert search(client, al, q="кошки", agent_key="coder").json()["results"] == []


def test_rate_limit_maps_to_429_with_retry_after(search_server, monkeypatch):
    client, _, build = search_server
    alice = build("alice")
    al = {"X-Test-User": "alice"}
    add_chat(alice, [{"content": "кошки"}])

    async def limit(*args, **kwargs):
        raise RateLimitError(7)

    monkeypatch.setattr(alice.search, "search", limit)
    response = search(client, al, q="кошки")
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "7"
    assert "Too many" in response.json()["detail"]


def test_query_timeout_degrades_safely(search_server, monkeypatch):
    client, _, build = search_server
    alice = build("alice")
    al = {"X-Test-User": "alice"}
    add_chat(alice, [{"content": "кошки"}])

    async def slow(*args, **kwargs):
        await asyncio.sleep(1.0)
        return {}

    monkeypatch.setattr(alice.search, "search", slow)
    monkeypatch.setattr(alice.search.settings, "query_timeout_ms", 20)
    response = search(client, al, q="кошки")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["degraded"] is True
    assert payload["degraded_reason"] == "model_timeout"
    assert payload["results"] == []


# -- наблюдаемость ------------------------------------------------------------------
def test_runtime_stats_and_admin_status_report_search(search_server):
    client, _, build = search_server
    alice = build("alice")
    admin = build("admin")
    al = {"X-Test-User": "alice"}
    ad = {"X-Test-User": "admin"}
    add_chat(alice, [{"content": "кошки для статистики"}], title="Статистика")
    # HTTP-запросы нужны, чтобы оба space были построены пулом и попали в live().
    assert search(client, al, q="кошки").status_code == 200
    assert search(client, ad, q="пусто").status_code == 200

    stats = alice.runtime_stats()
    assert stats["search"]["enabled"] is True
    assert stats["search"]["rows"] >= 1
    assert stats["search"]["chunks"] >= 1
    assert "search" in stats["databases"]
    assert stats["databases"]["search"].endswith("search.sqlite")
    assert (alice.search.path).exists()

    response = client.get("/api/admin/server", headers=ad)
    assert response.status_code == 200, response.text
    runtime = response.json()["runtime"]
    assert "search" in runtime
    assert runtime["search"]["enabled"] is True
    assert runtime["search"]["spaces"] >= 1
    assert runtime["search"]["chunks"] >= 1
    assert runtime["search"]["mode"] in ("lexical", "hybrid")


def test_pending_and_deferred_visibility_in_api_and_admin(search_server):
    client, _, build = search_server
    alice = build("alice")
    admin = build("admin")
    al = {"X-Test-User": "alice"}
    ad = {"X-Test-User": "admin"}
    add_chat(alice, [{"content": "кошки для видимости статистики"}])
    assert search(client, al, q="кошки").status_code == 200
    assert search(client, ad, q="пусто").status_code == 200

    # Пишем строки состояний напрямую: pending и deferred_limit должны быть
    # видны и в ответе поиска, и в административной сводке.
    alice.search.store.mark_error("ghost-pending", "queued", state="pending")
    alice.search.store.mark_error("ghost-deferred", "limit", state="deferred_limit")

    response = search(client, al, q="кошки")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["pending_chats"] >= 1
    assert payload["pending_jobs"] >= 1
    assert payload["deferred_limit"] >= 1

    admin_response = client.get("/api/admin/server", headers=ad)
    assert admin_response.status_code == 200, admin_response.text
    runtime_search = admin_response.json()["runtime"]["search"]
    assert runtime_search["pending_chats"] >= 1
    assert runtime_search["deferred_limit"] >= 1
