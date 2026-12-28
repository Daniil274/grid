# -*- coding: utf-8 -*-
"""Реестр инструкций: миграция legacy-блоков, API, CAS, точечные предложения."""

from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from web_chat import instruction_registry as registry
from web_chat import project_instructions as instructions
from web_chat.encryption import build_space_encryption
from web_chat.project_instructions_api import register_project_instructions_routes
from web_chat.projects import ProjectStore

SAME_SITE = {"Origin": "http://testserver"}


class _Space:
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


def _reg(project_id: str) -> str:
    return f"/api/projects/{project_id}/instruction-registry"


def _post(client, project_id, **body):
    return client.post(_reg(project_id), json=body)


def _legacy_user(space, project_id, text):
    state = instructions.read_state(space, project_id)
    return instructions.apply_action(
        space, project_id, action="save", base_revision=state["revision"], user_text=text
    )


def _legacy_agent(space, project_id, text, author="agent:engineer"):
    state = instructions.read_state(space, project_id)
    instructions.propose(
        space, project_id, base_revision=state["revision"], content=text, reason="r", author=author
    )
    pending = instructions.read_state(space, project_id)["proposals"][-1]
    return instructions.apply_action(
        space, project_id, action="accept", base_revision=state["revision"],
        proposal_id=pending["id"],
    )


# -- миграция и GET без побочных эффектов -------------------------------------------------


def test_empty_registry(client, project):
    response = client.get(_reg(project.id))
    assert response.status_code == 200
    assert response.json() == {
        "revision": 0, "archived": False, "sections": [], "systems": [], "rules": [], "proposals": [], "history": []
    }


def test_legacy_blocks_migrate_without_changing_text_and_get_is_readonly(space, client, project):
    # Каждый непустой legacy-блок целиком - ОДНО многострочное правило:
    # без автоматического разрезания по пустым строкам и без изменения текста.
    _legacy_user(space, project.id, "Первое правило.\n\nВторое\nмногострочное.")
    _legacy_agent(space, project.id, "Агентское один.\n\nАгентское два.")
    before = instructions.read_state(space, project.id)

    body = client.get(_reg(project.id)).json()
    assert body["revision"] == before["revision"] == 2
    assert [rule["content"] for rule in body["rules"]] == [
        "Первое правило.\n\nВторое\nмногострочное.", "Агентское один.\n\nАгентское два.",
    ]
    assert [rule["origin"] for rule in body["rules"]] == ["user", "agent"]
    assert all(rule["section_id"] is None and rule["enabled"] for rule in body["rules"])
    assert [entry["action"] for entry in body["history"]] == ["create_rule"] * 2
    assert body["history"][0]["author"] == "owner-1"
    assert body["history"][-1]["author"] == "agent:engineer"

    # GET ничего не меняет в legacy: ревизия и тексты прежние, повторный GET тот же.
    assert instructions.read_state(space, project.id) == before
    assert client.get(_reg(project.id)).json() == body


def test_legacy_history_synthesized_per_revision_and_restorable(space, client, project):
    # Прежние ревизии legacy-блока не схлопываются: каждая смена текста —
    # отдельная запись истории выведенного правила, доступная откату.
    _legacy_user(space, project.id, "первая версия")
    _legacy_user(space, project.id, "вторая версия\n\nс абзацем")

    body = client.get(_reg(project.id)).json()
    rule = next(item for item in body["rules"] if item["origin"] == "user")
    entries = [entry for entry in body["history"] if entry["rule_id"] == rule["id"]]
    assert [entry["action"] for entry in entries] == ["create_rule", "update_rule"]
    assert entries[0]["before"] is None
    assert entries[0]["after"]["content"] == "первая версия"
    assert entries[1]["before"]["content"] == "первая версия"
    assert entries[1]["after"]["content"] == "вторая версия\n\nс абзацем"
    assert len({entry["id"] for entry in entries}) == 2
    # Прежняя история по-прежнему читается через legacy read path.
    legacy = instructions.read_state(space, project.id)
    assert [item["user_text"] for item in legacy["history"]] == [
        "первая версия", "вторая версия\n\nс абзацем",
    ]

    restored = _post(
        client, project.id, base_revision=body["revision"], action="restore_rule",
        history_id=entries[1]["id"],
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["rules"][0]["content"] == "первая версия"


# -- разделы и правила владельца -------------------------------------------------------------


def test_sections_rules_update_and_section_null_means_general(client, project):
    created = _post(client, project.id, base_revision=0, action="create_section", title="Процессы")
    assert created.status_code == 200
    section = created.json()["sections"][0]
    assert created.json()["revision"] == 1

    rule = _post(
        client, project.id, base_revision=1, action="create_rule",
        section_id=section["id"], title="Тесты", content="Гоняй тесты.",
    ).json()
    assert rule["revision"] == 2
    page_rule = rule["rules"][0]
    assert page_rule["section_id"] == section["id"] and page_rule["origin"] == "user"

    moved = _post(
        client, project.id, base_revision=2, action="update_rule",
        rule_id=page_rule["id"], section_id=None, enabled=False,
    ).json()
    assert moved["rules"][0]["section_id"] is None and moved["rules"][0]["enabled"] is False

    stale = _post(client, project.id, base_revision=2, action="create_rule", content="x")
    assert stale.status_code == 409
    unknown_section = _post(
        client, project.id, base_revision=3, action="create_rule",
        section_id="sec-ghost", content="x",
    )
    assert unknown_section.status_code == 404
    unknown_rule = _post(
        client, project.id, base_revision=3, action="update_rule",
        rule_id="rule-ghost", content="x",
    )
    assert unknown_rule.status_code == 404


def test_pool_limit_per_origin(client, project):
    big = "я" * 3000
    assert _post(client, project.id, base_revision=0, action="create_rule", content=big).status_code == 200
    too_much = _post(client, project.id, base_revision=1, action="create_rule", content=big)
    assert too_much.status_code == 400


# -- точечные предложения агента ---------------------------------------------------------------


def test_propose_rule_create_then_accept_and_reject(space, client, project):
    state = registry.propose_rule(
        space, project.id, base_revision=0, operation="create_rule",
        title="Агентское", content="Делай так.", reason="быстрее", author="agent:engineer",
    )
    assert state["revision"] == 0 and state["rules"] == []
    proposal = state["proposals"][0]
    assert proposal["operation"] == "create_rule" and proposal["before"] is None
    assert proposal["after"]["content"] == "Делай так." and proposal["after"]["origin"] == "agent"

    rejected_state = registry.propose_rule(
        space, project.id, base_revision=0, operation="create_rule",
        content="Отклонить меня.", author="agent:engineer",
    )
    second_id = rejected_state["proposals"][1]["id"]
    rejected = _post(client, project.id, base_revision=0, action="reject", proposal_id=second_id)
    assert rejected.status_code == 200 and rejected.json()["revision"] == 0
    assert [p["id"] for p in rejected.json()["proposals"]] == [proposal["id"]]

    accepted = _post(client, project.id, base_revision=0, action="accept", proposal_id=proposal["id"])
    assert accepted.status_code == 200
    body = accepted.json()
    assert body["revision"] == 1 and body["proposals"] == []
    assert body["rules"][0]["origin"] == "agent" and body["rules"][0]["content"] == "Делай так."
    assert body["history"][-1]["action"] == "accept" and body["history"][-1]["author"] == "agent:engineer"
    # Блоковый API видит то же агентское правило.
    assert instructions.read_state(space, project.id)["agent_text"] == "Делай так."


def test_accept_stale_point_proposal_conflicts(space, client, project):
    created = _post(client, project.id, base_revision=0, action="create_rule", content="v1").json()
    rule_id = created["rules"][0]["id"]
    proposed = registry.propose_rule(
        space, project.id, base_revision=1, operation="update_rule",
        rule_id=rule_id, content="агентская версия", author="agent:engineer",
    )
    proposal_id = proposed["proposals"][0]["id"]
    assert proposed["proposals"][0]["before"]["content"] == "v1"

    updated = _post(
        client, project.id, base_revision=1, action="update_rule", rule_id=rule_id, content="v2"
    ).json()
    stale_accept = _post(
        client, project.id, base_revision=updated["revision"], action="accept", proposal_id=proposal_id
    )
    assert stale_accept.status_code == 409
    body = client.get(_reg(project.id)).json()
    assert body["rules"][0]["content"] == "v2"
    assert [p["id"] for p in body["proposals"]] == [proposal_id]


# -- legacy-предложение в реестре ----------------------------------------------------------------


def test_legacy_proposal_display_and_compatible_accept(space, client, project):
    _legacy_user(space, project.id, "моё правило")
    state = instructions.read_state(space, project.id)
    instructions.propose(
        space, project.id, base_revision=state["revision"],
        content="Новый агент.\n\nВторой абзац.", reason="причина", author="agent:engineer",
    )
    body = client.get(_reg(project.id)).json()
    legacy = body["proposals"][0]
    assert legacy["operation"] == "replace_block" and legacy["rule_id"] is None
    assert legacy["before"] is None
    assert legacy["after"]["content"] == "Новый агент.\n\nВторой абзац."
    assert legacy["author"] == "agent:engineer"

    accepted = _post(client, project.id, base_revision=body["revision"], action="accept", proposal_id=legacy["id"])
    assert accepted.status_code == 200
    result = accepted.json()
    assert result["proposals"] == []
    assert [r["content"] for r in result["rules"] if r["origin"] == "agent"] == [
        "Новый агент.\n\nВторой абзац."
    ]
    legacy_state = instructions.read_state(space, project.id)
    assert legacy_state["agent_text"] == "Новый агент.\n\nВторой абзац."
    assert legacy_state["proposals"] == []


def test_external_legacy_edit_reconciles_on_read(space, client, project):
    created = _post(client, project.id, base_revision=0, action="create_rule", content="реестровое").json()
    _legacy_user(space, project.id, "внешнее.\n\nlegacy")
    body = client.get(_reg(project.id)).json()
    # Внешнее изменение - тоже единый блок одним правилом, без split по абзацам.
    assert [r["content"] for r in body["rules"]] == ["внешнее.\n\nlegacy"]
    assert created["revision"] == 1 and body["revision"] == 2


# -- откат отдельного правила -----------------------------------------------------------------------


def test_restore_rule_to_before_snapshot_and_to_absence(client, project):
    created = _post(client, project.id, base_revision=0, action="create_rule", content="один").json()
    rule_id = created["rules"][0]["id"]
    updated = _post(
        client, project.id, base_revision=1, action="update_rule", rule_id=rule_id, content="два"
    ).json()
    update_entry = updated["history"][-1]["id"]

    restored = _post(
        client, project.id, base_revision=2, action="restore_rule", history_id=update_entry
    ).json()
    assert restored["rules"][0]["content"] == "один"
    assert restored["history"][-1]["action"] == "restore_rule"
    assert restored["history"][-1]["before"]["content"] == "два"
    assert restored["history"][-1]["after"]["content"] == "один"

    create_entry = restored["history"][0]["id"]
    removed = _post(
        client, project.id, base_revision=restored["revision"], action="restore_rule",
        history_id=create_entry,
    ).json()
    assert removed["rules"] == []
    assert removed["history"][-1]["after"] is None

    unknown = _post(
        client, project.id, base_revision=removed["revision"], action="restore_rule",
        history_id="hist-ghost",
    )
    assert unknown.status_code == 404


# -- архив, изоляция, protected ----------------------------------------------------------------------


def test_archived_is_read_only(client, space, project):
    assert _post(client, project.id, base_revision=0, action="create_rule", content="x").status_code == 200
    space.project_store.update(project.id, archived=True)
    body = client.get(_reg(project.id)).json()
    assert body["archived"] is True and len(body["rules"]) == 1
    assert _post(client, project.id, base_revision=1, action="create_rule", content="y").status_code == 409
    with pytest.raises(instructions.InstructionsArchived):
        registry.propose_rule(
            space, project.id, base_revision=1, operation="create_rule", content="y", author="agent:x"
        )


def test_unknown_and_foreign_projects_are_404(client, tmp_path, project):
    assert client.get(_reg("prj-ghost")).status_code == 404
    assert _post(client, "prj-ghost", base_revision=0, action="create_rule", content="x").status_code == 404
    foreign = _Space(tmp_path / "other")
    foreign_project = foreign.project_store.create("Чужой")
    assert client.get(_reg(foreign_project.id)).status_code == 404
    assert project.id != foreign_project.id


def test_protected_mode_seals_registry_texts(tmp_path, space, project):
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
        client = _client(space)
        sentinel = "sentinel-registry-rule-text"
        created = _post(
            client, project.id, base_revision=0, action="create_rule",
            title="sentinel-title", content=sentinel,
        )
        assert created.status_code == 200
        for path in tmp_path.glob(instructions.DB_NAME + "*"):
            raw = path.read_bytes()
            assert sentinel.encode() not in raw
            assert b"sentinel-title" not in raw
    finally:
        encryption.close()


def test_protected_without_codec_is_503(space, client, project, monkeypatch):
    monkeypatch.setenv("GRID_ENCRYPTION_MODE", "protected")
    assert client.get(_reg(project.id)).status_code == 503


# -- подключение в настоящем сервере -------------------------------------------------------------------


def test_registry_route_is_mounted_on_the_real_server(tmp_path):
    from core.context import ContextManager

    from tests.test_web_ui_routes import _DummySpace, _server

    dummy = _DummySpace()
    dummy._context_manager = ContextManager(persist_path=str(tmp_path / "conversations.json"))
    dummy.conversations_path = tmp_path / "conversations.json"
    store = ProjectStore(tmp_path / "projects.json")
    dummy.project_store = store
    dummy.project_exists = store.exists
    dummy.conversations_by_project = lambda: {}

    created = store.create("Grid")
    web_client = TestClient(_server(dummy).app, headers=SAME_SITE)
    response = web_client.get(_reg(created.id))
    assert response.status_code == 200 and response.json()["rules"] == []
    saved = web_client.post(
        _reg(created.id),
        json={"base_revision": 0, "action": "create_rule", "content": "через сервер"},
    )
    assert saved.status_code == 200 and saved.json()["rules"][0]["content"] == "через сервер"


def test_propose_archive_rule_then_accept_and_restore(space, client, project):
    # Точечный архив от агента: предложение само правило не трогает, после
    # принятия правило скрыто, restore по accept-истории возвращает его.
    created = _post(client, project.id, base_revision=0, action="create_rule", content="архивируемое агентом").json()
    rule_id = created["rules"][0]["id"]
    proposed = registry.propose_rule(
        space, project.id, base_revision=created["revision"], operation="archive_rule",
        rule_id=rule_id, author="agent:engineer", reason="устарело",
    )
    assert proposed["revision"] == created["revision"]
    assert [r["id"] for r in proposed["rules"]] == [rule_id]
    proposal = proposed["proposals"][-1]
    assert proposal["operation"] == "archive_rule" and proposal["rule_id"] == rule_id
    assert proposal["before"]["content"] == "архивируемое агентом"
    assert proposal["after"] is None

    accepted = _post(client, project.id, base_revision=created["revision"], action="accept", proposal_id=proposal["id"]).json()
    assert accepted["rules"] == [] and accepted["proposals"] == []
    entry = accepted["history"][-1]
    assert entry["action"] == "accept" and entry["rule_id"] == rule_id and entry["author"] == "agent:engineer"
    assert entry["before"]["content"] == "архивируемое агентом" and entry["after"] is None

    restored = _post(client, project.id, base_revision=accepted["revision"], action="restore_rule", history_id=entry["id"]).json()
    assert [r["content"] for r in restored["rules"]] == ["архивируемое агентом"]


def test_archive_proposal_stale_conflicts(space, client, project):
    # Правило изменилось между предложением и принятием: архив не применяется.
    created = _post(client, project.id, base_revision=0, action="create_rule", content="исходное").json()
    rule_id = created["rules"][0]["id"]
    proposed = registry.propose_rule(
        space, project.id, base_revision=created["revision"], operation="archive_rule",
        rule_id=rule_id, author="agent:engineer", reason="устарело",
    )
    proposal_id = proposed["proposals"][-1]["id"]
    updated = _post(client, project.id, base_revision=1, action="update_rule", rule_id=rule_id, content="обновлено владельцем").json()
    stale = _post(client, project.id, base_revision=updated["revision"], action="accept", proposal_id=proposal_id)
    assert stale.status_code == 409
    body = client.get(_reg(project.id)).json()
    assert [r["content"] for r in body["rules"]] == ["обновлено владельцем"]
    assert [p["id"] for p in body["proposals"]] == [proposal_id]


def test_archive_proposal_requires_existing_rule(space, project):
    with pytest.raises(registry.InstructionsNotFound):
        registry.propose_rule(
            space, project.id, base_revision=0, operation="archive_rule",
            rule_id="rule-ghost", author="agent:engineer", reason="устарело",
        )


# -- created_by: достоверное происхождение создания -----------------------------------------


def test_created_by_owner_create_and_owner_edit_preserves(client, project):
    created = _post(client, project.id, base_revision=0, action="create_rule", content="моё правило").json()
    rule = created["rules"][0]
    assert rule["created_by"] == "owner"
    updated = _post(
        client, project.id, base_revision=created["revision"], action="update_rule",
        rule_id=rule["id"], content="моё правило v2", enabled=False,
    ).json()
    assert updated["rules"][0]["created_by"] == "owner"
    # Редактор в истории — конкретный владелец, создатель остаётся ролью owner.
    assert updated["history"][-1]["author"] == "owner-1"
    assert updated["history"][-1]["after"]["created_by"] == "owner"


def test_created_by_agent_proposal_accept_and_owner_edit_preserves(space, client, project):
    proposed = registry.propose_rule(
        space, project.id, base_revision=0, operation="create_rule",
        content="агентское правило", reason="r", author="agent:engineer",
    )
    proposal = proposed["proposals"][0]
    assert proposal["author"] == "agent:engineer"
    assert proposal["after"]["created_by"] == "agent:engineer"

    accepted = _post(client, project.id, base_revision=0, action="accept", proposal_id=proposal["id"]).json()
    rule = accepted["rules"][0]
    # Согласование владельцем не подменяет создателя.
    assert rule["created_by"] == "agent:engineer"
    assert accepted["history"][-1]["author"] == "agent:engineer"

    edited = _post(
        client, project.id, base_revision=accepted["revision"], action="update_rule",
        rule_id=rule["id"], content="отредактировано владельцем",
    ).json()
    assert edited["rules"][0]["created_by"] == "agent:engineer"
    assert edited["history"][-1]["author"] == "owner-1"


def test_created_by_agent_update_of_owner_rule_keeps_owner(space, client, project):
    created = _post(client, project.id, base_revision=0, action="create_rule", content="v1").json()
    rule_id = created["rules"][0]["id"]
    proposed = registry.propose_rule(
        space, project.id, base_revision=created["revision"], operation="update_rule",
        rule_id=rule_id, content="v2 от агента", author="agent:engineer", reason="r",
    )
    proposal = proposed["proposals"][0]
    assert proposal["before"]["created_by"] == "owner"
    assert proposal["after"]["created_by"] == "owner"
    accepted = _post(
        client, project.id, base_revision=created["revision"], action="accept", proposal_id=proposal["id"]
    ).json()
    assert accepted["rules"][0]["content"] == "v2 от агента"
    assert accepted["rules"][0]["created_by"] == "owner"
    assert accepted["history"][-1]["author"] == "agent:engineer"


def test_created_by_legacy_is_null_and_restore_does_not_invent(space, client, project):
    _legacy_user(space, project.id, "первая версия")
    _legacy_user(space, project.id, "вторая версия")
    _legacy_agent(space, project.id, "агентская версия")
    body = client.get(_reg(project.id)).json()
    assert [rule["created_by"] for rule in body["rules"]] == [None, None]
    assert all(entry["after"]["created_by"] is None for entry in body["history"] if entry["after"])

    # Материализация первым POST и откат откатом имени не создают.
    sectioned = _post(client, project.id, base_revision=body["revision"], action="create_section", title="S").json()
    user_rule = next(r for r in sectioned["rules"] if r["origin"] == "user")
    update_entry = next(
        h for h in sectioned["history"]
        if h["action"] == "update_rule" and h["rule_id"] == user_rule["id"]
    )
    restored = _post(
        client, project.id, base_revision=sectioned["revision"], action="restore_rule",
        history_id=update_entry["id"],
    ).json()
    restored_rule = next(r for r in restored["rules"] if r["id"] == user_rule["id"])
    assert restored_rule["content"] == "первая версия"
    assert restored_rule["created_by"] is None


def test_created_by_legacy_accept_new_rule_and_inplace_update(space, client, project):
    # Новое правило из legacy-предложения получает автора предложения.
    state = instructions.read_state(space, project.id)
    instructions.propose(
        space, project.id, base_revision=state["revision"], content="Новый агент.",
        reason="r", author="agent:engineer",
    )
    body = client.get(_reg(project.id)).json()
    legacy_proposal = body["proposals"][0]
    assert legacy_proposal["after"]["created_by"] is None
    accepted = _post(
        client, project.id, base_revision=body["revision"], action="accept", proposal_id=legacy_proposal["id"]
    ).json()
    agent_rule = next(r for r in accepted["rules"] if r["origin"] == "agent")
    assert agent_rule["created_by"] == "agent:engineer"

    # Единственное прежнее правило обновляется на месте: created_by не подменяется.
    second = space.project_store.create("Второй")
    _legacy_agent(space, second.id, "старый агентский текст")
    rev2 = instructions.read_state(space, second.id)["revision"]
    registry.apply_registry_action(space, second.id, action="create_section", base_revision=rev2, title="S")
    state2 = instructions.read_state(space, second.id)
    instructions.propose(
        space, second.id, base_revision=state2["revision"], content="замена текста",
        reason="r", author="agent:other",
    )
    body2 = client.get(_reg(second.id)).json()
    accepted2 = _post(
        client, second.id, base_revision=body2["revision"], action="accept",
        proposal_id=body2["proposals"][0]["id"],
    ).json()
    agent_rule2 = next(r for r in accepted2["rules"] if r["origin"] == "agent")
    assert agent_rule2["content"] == "замена текста"
    assert agent_rule2["created_by"] is None


def test_created_by_restore_preserves_agent_source(space, client, project):
    proposed = registry.propose_rule(
        space, project.id, base_revision=0, operation="create_rule",
        content="v1", author="agent:engineer",
    )
    accepted = _post(
        client, project.id, base_revision=0, action="accept", proposal_id=proposed["proposals"][0]["id"]
    ).json()
    rule_id = accepted["rules"][0]["id"]
    updated = _post(
        client, project.id, base_revision=accepted["revision"], action="update_rule",
        rule_id=rule_id, content="v2",
    ).json()
    restored = _post(
        client, project.id, base_revision=updated["revision"], action="restore_rule",
        history_id=updated["history"][-1]["id"],
    ).json()
    assert restored["rules"][0]["content"] == "v1"
    assert restored["rules"][0]["created_by"] == "agent:engineer"
