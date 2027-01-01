"""Стыки профилей моделей и знакомства: HTTP, статика, JS и Usage."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from web_chat.deployment import Deployment
from web_chat.identity import User
from web_chat.pilot import PilotStore
from web_chat.server import PUBLIC_STATIC_FILES, WebChatServer, is_public_static
from web_chat.space import SpaceLayout, UserSpace
from web_chat.spaces import SpacePool
from web_chat.usage_snapshot import visible_snapshot

SAME_SITE = {"Origin": "http://testserver"}

ROOT = Path(__file__).resolve().parent.parent

CONFIG = """
settings:
  default_agent: helper
  working_directory: .
  allow_path_override: true
  mcp_enabled: false
isolation:
  enabled: false
prompt_templates:
  base: You are a careful assistant.
tools:
  file_read:
    type: function
    description: Read a file
agents:
  helper:
    name: Helper
    model: m1
    tools: [file_read]
models:
  m1:
    name: model-one
    provider: openrouter
providers:
  openrouter:
    name: openrouter
    base_url: https://example.com/v1
    api_key_env: TEST_OPENROUTER_KEY
"""


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GRID_CONFIG_DIR", str(tmp_path / "conf"))
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    system = tmp_path / "solo"
    system.mkdir()
    config = system / "config.yaml"
    config.write_text(CONFIG, encoding="utf-8")
    return Deployment(config_path=str(config), routing_path=None)


def _client(deployment: Deployment, *, snapshot=None, role: str = "user") -> TestClient:
    async def identify(connection):
        name = connection.headers.get("X-Test-User", "u1")
        return User(id=name, username=name, role=connection.headers.get("X-Test-Role", role))

    def space_for(user_id: str) -> UserSpace:
        root = Path(deployment.config_path).parent.parent / "users" / user_id
        return UserSpace(deployment, user_id=user_id, layout=SpaceLayout.under(root))

    server = WebChatServer(
        deployment,
        SpacePool(space_for),
        identify=identify,
        warm_user=None,
        trusted_hosts=("testserver",),
        snapshot=snapshot,
        pilot=PilotStore(),
    )
    return TestClient(server.app, headers=SAME_SITE)


def test_model_profiles_get_put_and_restore_through_real_server(deployment):
    client = _client(deployment)
    got = client.get("/api/model-profiles")
    assert got.status_code == 200
    data = got.json()
    assert data["admin"] is False
    assert {"opencode_go", "chatgpt", "openrouter", "custom"} <= set(data["profiles"])

    # Админская часть не-админу запрещена.
    denied = client.put("/api/model-profiles", json={"types": {"fast": "Fast"}})
    assert denied.status_code == 403

    changed = client.put(
        "/api/model-profiles",
        json={
            "personal": {
                "mine": {
                    "name": "Mine",
                    "providers": ["openrouter"],
                    "types": {"fast": ["m1"]},
                }
            },
            "active": "mine",
        },
    )
    assert changed.status_code == 200
    assert changed.json()["active"] == "mine"

    # Профиль сохранился на диск и восстанавливается в новом пространстве.
    fresh = _client(deployment)
    restored = fresh.get("/api/model-profiles").json()
    assert restored["active"] == "mine"
    assert restored["personal"]["mine"]["providers"] == ["openrouter"]
    assert restored["personal"]["mine"]["types"] == {"fast": ["m1"]}
    assert restored["admin"] is False

    saved = Path(deployment.config_path).parent.parent / "users" / "u1" / "model_profiles.json"
    assert saved.is_file()


def test_profiles_css_is_public_and_linked_in_page(deployment):
    assert "profiles.css" in PUBLIC_STATIC_FILES
    assert is_public_static("profiles.css")
    client = _client(deployment)
    css = client.get("/static/profiles.css")
    assert css.status_code == 200
    assert ".profiles" in css.text
    page = (ROOT / "apps" / "web_chat" / "index.html").read_text(encoding="utf-8")
    assert "/static/profiles.css" in page


def test_main_js_wires_profiles_and_pilot_has_no_timer_fallback():
    main = (ROOT / "apps" / "web_chat" / "js" / "main.js").read_text(encoding="utf-8")
    assert 'from "./profiles/index.js"' in main
    assert "initProfiles();" in main

    pilot = (ROOT / "apps" / "web_chat" / "js" / "ui" / "pilot.js").read_text(encoding="utf-8")
    assert "grid:profile-ready" in pilot
    assert "setTimeout" not in pilot
    assert "fallback" not in pilot


class _StubSnapshot:
    """Снимок со всеми видами источников: подключённый, неподключённый и ключ сервера."""

    def __init__(self):
        self.state = {
            "now": time.time(),
            "sources": [
                {"id": "key:openrouter", "kind": "key", "connected": True, "status": "live"},
                {"id": "chatgpt", "kind": "subscription", "connected": False, "status": "unavailable"},
                {"id": "server:engine", "kind": "server", "connected": True, "status": "live"},
            ],
        }

    def snapshot(self, user):
        return self.state

    async def snapshot_live(self, user):
        return self.state

    async def refresh(self, user, source, *, confirm=False):
        self.state = {**self.state, "sources": [s for s in self.state["sources"] if s["id"] == source]}
        return self.state


def test_usage_snapshot_api_hides_server_keys_from_non_admin(deployment):
    stub = _StubSnapshot()
    client = _client(deployment, snapshot=stub)
    body = client.get("/api/usage/snapshot", headers={"X-Test-User": "bob"}).json()
    ids = {source["id"] for source in body["sources"]}
    assert "key:openrouter" in ids
    assert "chatgpt" not in ids  # явно неподключённая личная карточка скрыта
    assert "server:engine" not in ids  # ключ оператора не отдаётся не-админу

    # Админу видно всё, включая ключи сервера.
    admin_body = client.get(
        "/api/usage/snapshot", headers={"X-Test-User": "root", "X-Test-Role": "admin"}
    ).json()
    assert {source["id"] for source in admin_body["sources"]} == {
        "key:openrouter", "chatgpt", "server:engine",
    }
    assert visible_snapshot(stub.state, SimpleNamespace(is_admin=True))["sources"] == stub.state["sources"]


def test_admin_active_is_personal_and_errors_keep_data_via_http(deployment):
    def make_client():
        async def identify(connection):
            name = connection.headers.get("X-Test-User", "u1")
            return User(id=name, username=name, role=connection.headers.get("X-Test-Role", "user"))

        def space_for(user_id: str) -> UserSpace:
            root = Path(deployment.config_path).parent.parent / "users" / user_id
            return UserSpace(
                deployment, user_id=user_id, layout=SpaceLayout.under(root),
                admin=(user_id == "u1"),
            )

        server = WebChatServer(
            deployment, SpacePool(space_for), identify=identify, warm_user=None,
            trusted_hosts=("testserver",), snapshot=None, pilot=PilotStore(),
        )
        return TestClient(server.app, headers=SAME_SITE)

    client = make_client()
    headers = {"X-Test-User": "u1", "X-Test-Role": "admin"}

    got = client.get("/api/model-profiles", headers=headers)
    assert got.status_code == 200
    assert got.json()["personal_active_supported"] is True

    created = client.put(
        "/api/model-profiles",
        headers=headers,
        json={
            "types": {"fast": "Fast", "strong": "Strong"},
            "profiles": {
                "custom": {"name": "Custom", "providers": [], "types": {}},
                "p1p": {
                    "name": "P1",
                    "providers": ["openrouter"],
                    "types": {"fast": ["m1"], "strong": ["m1"]},
                },
            },
            "orchestrate": {"default": "fast", "tiers": {"fast": "fast"}},
        },
    )
    assert created.status_code == 200, created.text

    # Выбор активного профиля админом — личный, не глобальный.
    chosen = client.put("/api/model-profiles", headers=headers, json={"active": "p1p"})
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["active"] == "p1p"
    assert chosen.json()["profiles"]["p1p"]["types"] == {
        "fast": ["m1"], "strong": ["m1"],
    }
    # Глобальный файл активность не меняет, выбор лежит в личном файле.
    import json
    import os
    global_path = Path(os.environ["GRID_CONFIG_DIR"]) / "model_profiles.json"
    assert global_path.is_file()
    assert json.loads(global_path.read_text(encoding="utf-8")).get("active", "custom") != "p1p"
    personal_path = Path(deployment.config_path).parent.parent / "users" / "u1" / "model_profiles.json"
    assert json.loads(personal_path.read_text(encoding="utf-8"))["active"] == "p1p"

    # Другой аккаунт не получает выбор админа.
    other = client.get("/api/model-profiles", headers={"X-Test-User": "u2", "X-Test-Role": "user"})
    assert other.status_code == 200
    assert other.json()["active"] == "custom"
    assert other.json()["admin"] is False

    # Ошибочный PUT возвращает 400 с понятной причиной и не стирает данные.
    before = client.get("/api/model-profiles", headers=headers).json()
    bad = client.put(
        "/api/model-profiles",
        headers=headers,
        json={
            "types": {"fast": "Fast"},
            "profiles": {
                "p1p": {"name": "P1", "providers": ["openrouter"], "types": {"fast": ["nope"]}}
            },
        },
    )
    assert bad.status_code == 400
    assert "nope" in bad.json()["detail"]
    after = client.get("/api/model-profiles", headers=headers).json()
    assert after["profiles"] == before["profiles"]
    assert after["types"] == before["types"]

    # Чтение после «reload»: новое пространство видит сохранённые цепочки и выбор.
    fresh = make_client()
    reloaded = fresh.get("/api/model-profiles", headers=headers).json()
    assert reloaded["active"] == "p1p"
    assert reloaded["profiles"]["p1p"]["types"] == {"fast": ["m1"], "strong": ["m1"]}
    assert reloaded["personal_active_supported"] is True
