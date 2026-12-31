"""Автороутер для тестировщика/пользователя не тратит ключ оператора.

Без подходящего ключа пользователя маршрут выбирается локально и не требует
запроса к модели; с собственным ключом подпись идёт только им. Админский
сценарий по умолчанию по-прежнему использует ключ оператора.
"""

from __future__ import annotations

from types import SimpleNamespace

import yaml

import core.routing as routing_module
from core.config import Config
from core.credentials import OperatorCredentials
from core.routing import AutoRouter, LocalRouter
from web_chat.entitlements import Entitlement, UserCredentials


class FakeClient:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.calls += 1
        reply = self.replies.pop(0)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])


def _system_config(agents, default_agent, *, api="chat"):
    return {
        "settings": {"default_agent": default_agent},
        "providers": {
            "p": {
                "name": "p",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_env": "ROUTER_TEST_KEY",
            }
        },
        "models": {"m": {"name": "m", "provider": "p"}},
        "agents": {
            key: {"name": key, "model": "m", "description": desc}
            for key, (desc, _extra) in agents.items()
        },
        "routing": {
            "model": "m",
            "api": api,
            "default_system": "main",
            "systems": {
                "main": {"config": "config.yaml", "description": "General assistant"},
                "video": {"config": "video.yaml", "description": "Video editing"},
            },
        },
    }


def _make_catalog(tmp_path, *, api="chat"):
    video = _system_config(
        {
            "director": ("Coordinates video editing", {}),
            "annotator": ("Scene detection and annotation", {}),
        },
        "director",
        api=api,
    )
    (tmp_path / "video.yaml").write_text(yaml.safe_dump(video), encoding="utf-8")
    root = _system_config(
        {
            "chat": ("Talks with the user", {}),
            "coder": ("Writes code", {}),
        },
        "chat",
        api=api,
    )
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(root), encoding="utf-8")
    return Config(str(path))


def _tester_credentials():
    """Tester без собственных ключей: пул оператора ему не полагается."""
    entitlement = Entitlement(
        "default",
        "Default",
        None,
        frozenset(),
        ("*",),
        SimpleNamespace(),
    )
    return UserCredentials("tester-1", lambda: entitlement, SimpleNamespace(), None)


def test_tester_without_key_routes_locally_without_operator_spend(tmp_path, monkeypatch):
    monkeypatch.setenv("ROUTER_TEST_KEY", "operator-secret")
    root = _make_catalog(tmp_path)
    calls = []

    def forbidden_operator(*args, **kwargs):
        calls.append("operator")
        raise AssertionError("OperatorCredentials must not be built for a tester")

    monkeypatch.setattr(routing_module, "OperatorCredentials", forbidden_operator)
    monkeypatch.setattr(
        routing_module,
        "httpx",
        SimpleNamespace(AsyncClient=lambda *a, **k: (_ for _ in ()).throw(AssertionError("network client"))),
    )

    auto = AutoRouter.from_config(root, credentials=_tester_credentials())

    assert auto is not None
    assert isinstance(auto.router, LocalRouter)
    assert calls == []
    route = __import__("asyncio").run(auto.route("cut the clip"))
    assert (route.system, route.agent) == ("main", "chat")


def test_tester_without_key_and_decisions_api_stays_local(tmp_path, monkeypatch):
    monkeypatch.setenv("ROUTER_TEST_KEY", "operator-secret")
    root = _make_catalog(tmp_path, api="decisions")
    monkeypatch.setattr(
        routing_module,
        "OperatorCredentials",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("operator key")),
    )
    monkeypatch.setattr(
        routing_module.httpx,
        "AsyncClient",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("network client")),
    )

    auto = AutoRouter.from_config(root, credentials=_tester_credentials())

    assert auto is not None and isinstance(auto.router, LocalRouter)


async def test_user_router_uses_users_own_key_not_operator(tmp_path, monkeypatch):
    monkeypatch.setenv("ROUTER_TEST_KEY", "operator-secret")
    root = _make_catalog(tmp_path)
    entitlement = Entitlement(
        "default",
        "Default",
        None,
        frozenset({"openrouter"}),
        ("*",),
        SimpleNamespace(),
    )

    class OwnVault:
        def has(self, user_id, kind):
            return kind == "openrouter"

        def status(self, user_id, kind):
            return "ok"

        async def credential(self, user_id, kind):
            from core.credentials import Credential

            return Credential("user-secret", "own")

    user = UserCredentials("user-1", lambda: entitlement, SimpleNamespace(), OwnVault())
    fake_client = FakeClient('{"choice": "video"}', '{"choice": "annotator"}')
    captured = {}

    class FakeManager:
        def __init__(self, config, *, access):
            captured["access"] = access

        def get_openai_client_for_model(self, key):
            return fake_client, "m"

    monkeypatch.setattr(routing_module, "ModelManager", FakeManager)
    monkeypatch.setattr(
        routing_module,
        "OperatorCredentials",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("operator key")),
    )

    auto = AutoRouter.from_config(root, credentials=user)

    assert auto is not None
    assert captured["access"].credentials is user
    route = await auto.route("annotate clip.mp4")
    assert (route.system, route.agent) == ("video", "annotator")
    assert fake_client.calls == 2


async def test_admin_default_keeps_operator_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("ROUTER_TEST_KEY", "operator-secret")
    root = _make_catalog(tmp_path)
    fake_client = FakeClient('{"choice": "video"}', '{"choice": "director"}')
    captured = {}

    class FakeManager:
        def __init__(self, config, *, access):
            captured["access"] = access

        def get_openai_client_for_model(self, key):
            return fake_client, "m"

    monkeypatch.setattr(routing_module, "ModelManager", FakeManager)

    auto = AutoRouter.from_config(root)

    assert auto is not None
    assert isinstance(captured["access"].credentials, OperatorCredentials)
    assert captured["access"].credentials.available(root.get_provider("p"))
    route = await auto.route("cut the clip")
    assert (route.system, route.agent) == ("video", "director")
