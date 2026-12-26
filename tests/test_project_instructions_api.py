# -*- coding: utf-8 -*-
"""Инструкции проекта: API владельца, CAS и разделение блоков.

Роуты монтируются на минимальной оболочке с подменой ``current_space``;
отдельный тест проверяет настоящее подключение в :class:`WebChatServer`
(как в ``test_projects_api``). Хранилище — настоящая SQLite рядом с
``projects.json`` фиктивной области.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from web_chat import project_instructions as instructions
from web_chat.encryption import build_space_encryption
from web_chat.project_instructions_api import register_project_instructions_routes
from web_chat.projects import ProjectStore

SAME_SITE = {"Origin": "http://testserver"}


class _Space:
    """Лёгкое пространство: настоящий ProjectStore, больше ничего."""

    def __init__(self, root: Path, user_id: str = "owner-1") -> None:
        self.user_id = user_id
        self.conversations_path = root / "conversations.json"
        self.project_store = ProjectStore(root / "projects.json")


def _client(space) -> TestClient:
    app = FastAPI()
    api = APIRouter()

    async def current_space():
        yield space

    register_project_instructions_routes(api, current_space)
    app.include_router(api)
    return TestClient(app)


@pytest.fixture
def space(tmp_path):
    return _Space(tmp_path)


@pytest.fixture
def client(space):
    return _client(space)


@pytest.fixture
def project(space):
    return space.project_store.create("Grid")


def _url(project_id: str) -> str:
    return f"/api/projects/{project_id}/instructions"


def _save(client, project_id, base_revision, user_text):
    return client.post(
        _url(project_id),
        json={"base_revision": base_revision, "action": "save", "user_text": user_text},
    )


# -- форма состояния и сохранение пользовательского блока ------------------------


def test_empty_state_shape(client, project):
    response = client.get(_url(project.id))
    assert response.status_code == 200
    assert response.json() == {
        "revision": 0,
        "user_text": "",
        "agent_text": "",
        "proposals": [],
        "history": [],
    }


def test_save_changes_only_the_user_block(client, project):
    response = _save(client, project.id, 0, "Всегда гоняй тесты.")
    assert response.status_code == 200
    body = response.json()
    assert body["revision"] == 1
    assert body["user_text"] == "Всегда гоняй тесты."
    assert body["agent_text"] == ""
    assert body["history"] == [
        {"revision": 1, "user_text": "Всегда гоняй тесты.", "agent_text": "", "author": "owner-1"}
    ]

    # Подмешанный agent_text в теле save игнорируется: у владельца нет этого поля.
    sneaky = client.post(
        _url(project.id),
        json={
            "base_revision": 1,
            "action": "save",
            "user_text": "Ещё правило.",
            "agent_text": "подмена",
        },
    )
    assert sneaky.status_code == 200
    assert sneaky.json()["agent_text"] == ""


def test_cas_conflict_is_409_and_changes_nothing(client, project):
    assert _save(client, project.id, 0, "первое").status_code == 200
    stale = _save(client, project.id, 0, "второе")
    assert stale.status_code == 409
    body = client.get(_url(project.id)).json()
    assert body["revision"] == 1 and body["user_text"] == "первое"
    assert len(body["history"]) == 1


# -- предложения агента и утверждение --------------------------------------------


def test_proposal_waits_for_the_owner_then_replaces_the_agent_block(space, client, project):
    assert _save(client, project.id, 0, "правила владельца").status_code == 200
    state = instructions.propose(
        space,
        project.id,
        base_revision=1,
        content="Блок агента целиком.",
        reason="так быстрее",
        author="engineer",
    )
    # Предложение видно, но агентский блок ещё не тронут.
    assert state["revision"] == 1 and state["agent_text"] == ""
    assert state["proposals"] == [
        {
            "id": state["proposals"][0]["id"],
            "content": "Блок агента целиком.",
            "reason": "так быстрее",
            "author": "engineer",
            "base_revision": 1,
        }
    ]

    proposal_id = state["proposals"][0]["id"]
    accepted = client.post(
        _url(project.id),
        json={"base_revision": 1, "action": "accept", "proposal_id": proposal_id},
    )
    assert accepted.status_code == 200
    body = accepted.json()
    assert body["revision"] == 2
    assert body["user_text"] == "правила владельца"
    assert body["agent_text"] == "Блок агента целиком."
    assert body["proposals"] == []
    # Авторство агентского блока сохранено в истории ревизии.
    assert body["history"][-1] == {
        "revision": 2,
        "user_text": "правила владельца",
        "agent_text": "Блок агента целиком.",
        "author": "engineer",
    }

    # Повторное утверждение того же предложения невозможно.
    again = client.post(
        _url(project.id),
        json={"base_revision": 2, "action": "accept", "proposal_id": proposal_id},
    )
    assert again.status_code == 404


def test_reject_drops_the_proposal_without_a_revision(space, client, project):
    state = instructions.propose(
        space, project.id, base_revision=0, content="черновик", reason="", author="agent"
    )
    proposal_id = state["proposals"][0]["id"]
    rejected = client.post(
        _url(project.id),
        json={"base_revision": 0, "action": "reject", "proposal_id": proposal_id},
    )
    assert rejected.status_code == 200
    body = rejected.json()
    assert body["revision"] == 0 and body["proposals"] == [] and body["history"] == []


def test_propose_with_stale_base_revision_conflicts(space, client, project):
    assert _save(client, project.id, 0, "x").status_code == 200
    with pytest.raises(instructions.InstructionsConflict):
        instructions.propose(
            space, project.id, base_revision=0, content="y", reason="r", author="agent"
        )


# -- откат и неизменяемость истории ------------------------------------------------


def test_restore_adds_a_new_revision_and_keeps_history(client, project):
    assert _save(client, project.id, 0, "один").status_code == 200
    assert _save(client, project.id, 1, "два").status_code == 200
    restored = client.post(
        _url(project.id),
        json={"base_revision": 2, "action": "restore", "target_revision": 1},
    )
    assert restored.status_code == 200
    body = restored.json()
    assert body["revision"] == 3 and body["user_text"] == "один"
    assert [entry["user_text"] for entry in body["history"]] == ["один", "два", "один"]


def test_restore_unknown_revision_is_404(client, project):
    response = client.post(
        _url(project.id),
        json={"base_revision": 0, "action": "restore", "target_revision": 9},
    )
    assert response.status_code == 404


# -- лимиты, архив, чужие проекты ----------------------------------------------------


def test_block_limit_4000(client, space, project):
    too_long = "я" * 4001
    assert _save(client, project.id, 0, too_long).status_code == 400
    with pytest.raises(ValueError):
        instructions.propose(
            space, project.id, base_revision=0, content=too_long, reason="", author="agent"
        )
    assert _save(client, project.id, 0, "я" * 4000).status_code == 200


def test_archived_project_is_read_only(client, space, project):
    assert _save(client, project.id, 0, "до архива").status_code == 200
    space.project_store.update(project.id, archived=True)

    assert client.get(_url(project.id)).status_code == 200
    assert _save(client, project.id, 1, "после архива").status_code == 409
    with pytest.raises(instructions.InstructionsArchived):
        instructions.propose(
            space, project.id, base_revision=1, content="x", reason="", author="agent"
        )


def test_unknown_and_foreign_projects_are_404(client, tmp_path, project):
    assert client.get(_url("prj-ghost")).status_code == 404
    assert _save(client, "prj-ghost", 0, "x").status_code == 404

    foreign = _Space(tmp_path / "other")
    foreign_project = foreign.project_store.create("Чужой")
    assert client.get(_url(foreign_project.id)).status_code == 404
    assert project.id != foreign_project.id


# -- приватность файла и protected-режим ---------------------------------------------


def test_database_is_private_and_outside_the_workspace(tmp_path, client, project, space):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    space.workspace_path = workspace
    assert _save(client, project.id, 0, "секретное правило").status_code == 200

    db = tmp_path / instructions.DB_NAME
    assert db.is_file()
    assert oct(db.stat().st_mode & 0o777) == "0o600"
    assert instructions.db_path(space) == db
    assert not list(workspace.rglob(instructions.DB_NAME))


def test_protected_mode_seals_the_texts(tmp_path, space, project):
    key = Fernet.generate_key().decode()
    encryption = build_space_encryption(
        user_id="owner-1",
        root=tmp_path,
        environ={"GRID_ENCRYPTION_MODE": "protected", "GRID_SECRETS_KEY": key},
        secrets_path=tmp_path / "secrets.key",
    )
    assert encryption is not None
    try:
        space.encryption = encryption
        sentinel_user = "sentinel-user-block-text"
        sentinel_agent = "sentinel-agent-block-text"
        client = _client(space)
        assert _save(client, project.id, 0, sentinel_user).status_code == 200
        state = instructions.propose(
            space, project.id, base_revision=1, content=sentinel_agent, reason="", author="agent"
        )
        proposal_id = state["proposals"][0]["id"]
        accepted = client.post(
            _url(project.id),
            json={"base_revision": 1, "action": "accept", "proposal_id": proposal_id},
        )
        assert accepted.status_code == 200
        assert accepted.json()["agent_text"] == sentinel_agent

        for path in tmp_path.glob(instructions.DB_NAME + "*"):
            raw = path.read_bytes()
            assert sentinel_user.encode() not in raw
            assert sentinel_agent.encode() not in raw
    finally:
        encryption.close()


def test_protected_without_encryption_is_explicitly_unavailable(space, client, project, monkeypatch):
    monkeypatch.setenv("GRID_ENCRYPTION_MODE", "protected")
    assert instructions.is_available(space) is False
    assert client.get(_url(project.id)).status_code == 503
    assert _save(client, project.id, 0, "x").status_code == 503


def test_is_available_for_a_plain_space(space):
    assert instructions.is_available(space) is True
    assert instructions.is_available(object()) is False


def test_db_path_never_lands_inside_the_workspace(tmp_path):
    from types import SimpleNamespace

    only_workspace = SimpleNamespace(workspace_path=tmp_path / "ws")
    assert instructions.db_path(only_workspace) == tmp_path / instructions.DB_NAME


# -- подключение в настоящем сервере ---------------------------------------------------


def test_routes_are_mounted_on_the_real_server(tmp_path):
    from core.context import ContextManager

    from tests.test_web_ui_routes import _DummySpace, _server

    dummy = _DummySpace()
    manager = ContextManager(persist_path=str(tmp_path / "conversations.json"))
    dummy._context_manager = manager
    dummy.conversations_path = tmp_path / "conversations.json"
    store = ProjectStore(tmp_path / "projects.json")
    dummy.project_store = store
    dummy.project_exists = store.exists
    dummy.conversations_by_project = lambda: {}

    created = store.create("Grid")
    web_client = TestClient(_server(dummy).app, headers=SAME_SITE)
    response = web_client.get(_url(created.id))
    assert response.status_code == 200
    assert response.json()["revision"] == 0
    saved = web_client.post(
        _url(created.id),
        json={"base_revision": 0, "action": "save", "user_text": "через сервер"},
    )
    assert saved.status_code == 200 and saved.json()["user_text"] == "через сервер"
