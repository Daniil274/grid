"""Инструкции проекта владельца на ходу и предложение агента по агентскому блоку.

Покрытие: снимок на ход (обновление со следующего хода, без протекания
между чатами общего агента), отсутствие текстов проекта в debug/metadata
и в памяти, гость/чужой проект без секции, предложение через доверенную
привязку хоста (автор строит хост, лимит 4000, пользовательский текст
агенту недоступен для записи).
"""

import json
import sys
from types import SimpleNamespace

import pytest

from core.config.prompt_sections import PromptSection
from core.factory.turns import TurnRunner
from core.managers.instructions_builder import InstructionsBuilder
from tools import project_tools
from web_chat.projects import ProjectNotFound, ProjectUnavailable
from web_chat.space import UserSpace

USER_A = "USER-SECRET-A"
AGENT_A = "AGENT-SECRET-A"
USER_B = "USER-SECRET-B"
AGENT_B = "AGENT-SECRET-B"


class FakeConfig:
    def build_agent_prompt_sections(self, agent_key):
        return [PromptSection(key="base_prompt", content="BASE PROMPT", scope="static")]

    def get_memory_config(self):
        return None

    def get_working_directory(self):
        return "/tmp/ws"

    def get_config_directory(self):
        return None


class FakeContextManager:
    def __init__(self):
        self.metadata = {}
        self.current = "ctx-a"

    def get_current_context_id(self):
        return self.current

    def get_conversation_context(self):
        return ""

    def set_metadata(self, key, value):
        self.metadata[key] = value


def _builder():
    return InstructionsBuilder(FakeConfig(), FakeContextManager())


def test_project_section_in_prompt_but_not_in_debug():
    builder = _builder()
    secret = (
        "## Инструкции проекта\nРевизия: 3\n"
        "Инструкции владельца проекта:\n" + USER_A + "\n\n"
        "Инструкции агента проекта:\n" + AGENT_A
    )
    assembly = builder.assemble_model_context("engineer", project_instructions=secret)
    assert USER_A in assembly.instructions and AGENT_A in assembly.instructions
    assert "BASE PROMPT" in assembly.instructions

    payload = assembly.to_debug_payload()
    shown = repr(payload)
    assert USER_A not in shown and AGENT_A not in shown
    project = next(s for s in payload["sections"] if s["key"] == "project_instructions")
    assert "content" not in project and "preview" not in project
    assert project["length"] == len(secret)
    # Обычные секции в debug ведут себя как раньше - с текстом для инспектора.
    base = next(s for s in payload["sections"] if s["key"] == "base_prompt")
    assert base["content"] == "BASE PROMPT"

    keys = [s.key for s in assembly.sections]
    pair = [k for k in keys if k in ("base_prompt", "project_instructions")]
    assert pair == ["base_prompt", "project_instructions"]


def _runner_with(provider=None):
    runner = object.__new__(TurnRunner)
    if provider is not None:
        runner.project_instructions_snapshot = provider
    return runner


def test_snapshot_rendering_empty_and_broken_provider():
    state = {"revision": 3, "user_text": USER_A, "agent_text": AGENT_A}
    runner = _runner_with(lambda cid: state)
    section = runner.project_instructions_section("ctx-a")
    assert section is not None
    assert "Инструкции владельца проекта:" in section and USER_A in section
    assert "Инструкции агента проекта:" in section and AGENT_A in section
    assert "Ревизия: 3" in section
    assert "приоритетнее" in section

    # Нет привязки хоста (гость / CLI) - секции нет вообще.
    assert _runner_with().project_instructions_section("ctx-a") is None
    # Пустые блоки, не-dict и битый провайдер - тоже None, ход не падает.
    assert _runner_with(lambda cid: {"revision": 1, "user_text": " ", "agent_text": ""}).project_instructions_section("c") is None
    assert _runner_with(lambda cid: "nope").project_instructions_section("c") is None
    assert _runner_with(lambda cid: {"user_text": 123, "agent_text": "x"}).project_instructions_section("c") is None

    def broken(cid):
        raise RuntimeError("boom")

    assert _runner_with(broken).project_instructions_section("c") is None
    # Только агентский блок - без владельческого заголовка и без приоритета.
    only_agent = _runner_with(lambda cid: {"agent_text": AGENT_A}).project_instructions_section("c")
    assert only_agent is not None and AGENT_A in only_agent
    assert "Инструкции владельца проекта:" not in only_agent


def test_snapshot_is_per_turn_and_updates_apply_next_turn():
    states = {"ctx-a": {"revision": 1, "user_text": USER_A, "agent_text": AGENT_A}}
    runner = _runner_with(lambda cid: states.get(cid))
    first = runner.project_instructions_section("ctx-a")
    states["ctx-a"] = {"revision": 2, "user_text": USER_B, "agent_text": AGENT_B}
    second = runner.project_instructions_section("ctx-a")
    assert first is not None and USER_A in first and "Ревизия: 1" in first
    assert second is not None and USER_B in second and AGENT_B in second
    assert USER_A not in second and AGENT_A not in second
    assert "Ревизия: 2" in second


def test_prepare_instructions_redacts_debug_and_never_mixes_chats():
    states = {
        "ctx-a": {"revision": 1, "user_text": USER_A, "agent_text": AGENT_A},
        "ctx-b": {"revision": 1, "user_text": USER_B, "agent_text": AGENT_B},
    }
    cm = FakeContextManager()
    runner = _runner_with(lambda cid: states.get(cid))
    runner.instructions_builder = InstructionsBuilder(FakeConfig(), cm)
    runner.context_manager = cm
    runner._logged_agents = {"engineer"}  # FULL PROMPT лог в тесте не нужен

    cm.current = "ctx-a"
    out_a = runner._prepare_instructions(
        "engineer", None, False, project_instructions=runner.project_instructions_section("ctx-a")
    )
    assert USER_A in out_a and AGENT_A in out_a
    assert USER_B not in out_a and AGENT_B not in out_a
    assert "historical_memory" not in out_a
    meta = repr(cm.metadata)
    assert USER_A not in meta and AGENT_A not in meta
    assert "project_instructions redacted" in cm.metadata["agent_instructions"]

    cm.current = "ctx-b"
    out_b = runner._prepare_instructions(
        "engineer", None, False, project_instructions=runner.project_instructions_section("ctx-b")
    )
    assert USER_B in out_b and AGENT_B in out_b
    assert USER_A not in out_b and AGENT_A not in out_b
    meta = repr(cm.metadata)
    assert USER_B not in meta and AGENT_B not in meta

    # Чат без проекта: секции нет, ничего чужого не остаётся.
    cm.current = "ctx-none"
    out_none = runner._prepare_instructions(
        "engineer", None, False, project_instructions=runner.project_instructions_section("ctx-none")
    )
    assert USER_A not in out_none and USER_B not in out_none
    assert "BASE PROMPT" in out_none


class FakeConversations:
    def __init__(self, data):
        self.data = data

    def has_context(self, context_id):
        return context_id in self.data

    def branch_root(self, context_id):
        return self.data[context_id].get("root", context_id)

    def get_context_metadata(self, context_id):
        return dict(self.data.get(context_id, {}))


class FakeStore:
    def __init__(self, project_ids):
        self.projects = {pid: SimpleNamespace(id=pid, title=pid) for pid in project_ids}

    def get(self, project_id):
        return self.projects.get(project_id)


def _fake_module(states, calls, available=True):
    def read_state(space, project_id):
        calls.append(("read", space, project_id))
        return dict(states[project_id])

    def propose(space, project_id, *, base_revision, content, reason, author):
        calls.append(("propose", space, project_id, base_revision, content, reason, author))
        current = states[project_id]["revision"]
        if base_revision != current:
            return {"status": "conflict", "revision": current}
        return {"status": "proposed", "revision": current + 1}

    return SimpleNamespace(
        is_available=lambda space: available, read_state=read_state, propose=propose
    )


def _space(conversations, store):
    space = object.__new__(UserSpace)
    space.user_id = "user-1"
    space.conversations = conversations
    # project_store - read-only property: стор живёт в _project_store.
    space._project_store = store
    return space


def _install_module(monkeypatch, module):
    monkeypatch.setitem(sys.modules, "web_chat.project_instructions", module)
    monkeypatch.setattr("web_chat.project_instructions", module, raising=False)


def test_space_binding_snapshot_only_for_own_project_chats(monkeypatch):
    states = {"prj-1": {"revision": 5, "user_text": USER_A, "agent_text": AGENT_A}}
    calls = []
    _install_module(monkeypatch, _fake_module(states, calls))
    conversations = FakeConversations({
        "ctx-a": {"root": "ctx-a", "project_id": "prj-1"},
        "ctx-plain": {"root": "ctx-plain"},
        "ctx-evil": {"root": "ctx-evil", "project_id": "prj-evil"},
    })
    space = _space(conversations, FakeStore(["prj-1"]))

    snapshot = space.project_instructions_for_context("ctx-a")
    assert snapshot == {"revision": 5, "user_text": USER_A, "agent_text": AGENT_A}
    assert calls == [("read", space, "prj-1")]
    snapshot["user_text"] = "mutated"
    assert space.project_instructions_for_context("ctx-a")["user_text"] == USER_A

    # Без проекта, гость (контекста в пространстве владельца нет) и чужой
    # project_id: снимка нет, модуль даже не спрашиваем.
    calls.clear()
    assert space.project_instructions_for_context("ctx-plain") is None
    assert space.project_instructions_for_context("ctx-guest") is None
    assert space.project_instructions_for_context("ctx-evil") is None
    assert calls == []


def test_space_binding_unavailable_module_and_propose_author(monkeypatch):
    # Модуля нет вовсе (соседняя часть не подключена): снимка нет, предложение - отказ.
    # None в sys.modules = импортировать нечего, даже если файл на диске есть.
    monkeypatch.setitem(sys.modules, "web_chat.project_instructions", None)
    monkeypatch.delattr("web_chat.project_instructions", raising=False)
    space = _space(FakeConversations({"ctx-a": {"project_id": "prj-1"}}), FakeStore(["prj-1"]))
    assert space.project_instructions_for_context("ctx-a") is None
    with pytest.raises(ProjectUnavailable):
        space.propose_project_instructions(
            "prj-1", base_revision=1, content="NEW", reason="r", author_agent="engineer"
        )

    # is_available(space) ложно - та же недоступность.
    calls = []
    _install_module(monkeypatch, _fake_module({}, calls, available=False))
    assert space.project_instructions_for_context("ctx-a") is None
    assert calls == []

    # Предложение: автора строит хост, space и аргументы уходят в propose как есть.
    states = {"prj-1": {"revision": 5, "user_text": USER_A, "agent_text": AGENT_A}}
    _install_module(monkeypatch, _fake_module(states, calls))
    out = space.propose_project_instructions(
        "prj-1", base_revision=5, content="NEW AGENT BLOCK", reason="why", author_agent="engineer"
    )
    assert out == {"status": "proposed", "revision": 6}
    kind, seen_space, pid, base_revision, content, reason, author = calls[-1]
    assert kind == "propose" and seen_space is space and pid == "prj-1"
    assert base_revision == 5 and content == "NEW AGENT BLOCK" and reason == "why"
    assert author == "agent:engineer"
    with pytest.raises(ProjectNotFound):
        space.propose_project_instructions(
            "prj-evil", base_revision=1, content="NEW", reason="r", author_agent="engineer"
        )


def _tool_ctx(factory):
    return SimpleNamespace(context=SimpleNamespace(
        factory=factory, user_id="user-1", agent_id="engineer"
    ))


async def _propose(tool_ctx, **arguments):
    raw = await project_tools.project_instructions_propose.on_invoke_tool(
        tool_ctx, json.dumps(arguments)
    )
    return json.loads(raw)


async def test_propose_tool_uses_host_binding_and_host_author():
    calls = []

    def binding(project_id, *, base_revision, content, reason, author_agent):
        calls.append({
            "project_id": project_id, "base_revision": base_revision,
            "content": content, "reason": reason, "author_agent": author_agent,
        })
        return {"status": "proposed", "revision": base_revision + 1}

    factory = SimpleNamespace(project_instructions_propose=binding)
    out = await _propose(
        _tool_ctx(factory), project_id="prj-1", base_revision=3,
        content="NEW AGENT BLOCK", reason="потому что",
    )
    assert out == {"status": "proposed", "revision": 4}
    assert calls == [{
        "project_id": "prj-1", "base_revision": 3,
        "content": "NEW AGENT BLOCK", "reason": "потому что", "author_agent": "engineer",
    }]


async def test_propose_tool_limit_conflict_and_no_binding():
    calls = []

    def binding(project_id, *, base_revision, content, reason, author_agent):
        calls.append(content)
        return {"status": "conflict", "revision": 9}

    factory = SimpleNamespace(project_instructions_propose=binding)
    # Ровно 4000 - можно, следующий символ - отказ до вызова хоста.
    ok = await _propose(
        _tool_ctx(factory), project_id="prj-1", base_revision=3,
        content="x" * 4000, reason="r",
    )
    assert ok == {"status": "conflict", "revision": 9}  # конфликт ревизии пробрасывается как есть
    too_long = await _propose(
        _tool_ctx(factory), project_id="prj-1", base_revision=3,
        content="x" * 4001, reason="r",
    )
    assert too_long["code"] == "invalid" and too_long["isError"]
    assert calls == ["x" * 4000]

    refused = await _propose(
        _tool_ctx(SimpleNamespace()), project_id="prj-1", base_revision=3,
        content="NEW", reason="r",
    )
    assert refused["code"] == "unavailable" and refused["isError"]


def test_propose_tool_registered_and_has_no_user_text_write():
    assert "project_instructions_propose" in project_tools.PROJECT_TOOLS
    assert set(project_tools.TOOL_EFFECTS) == set(project_tools.PROJECT_TOOLS)
    assert set(project_tools.TOOL_ISOLATION) == set(project_tools.PROJECT_TOOLS)
    schema = project_tools.project_instructions_propose.params_json_schema
    properties = schema.get("properties", {})
    # Точечная форма добавляет только поля одного правила; прямой записи
    # пользовательского текста и авторства по-прежнему нет.
    assert set(properties) == {
        "project_id", "base_revision", "content", "reason",
        "operation", "rule_id", "title", "section_id", "enabled",
    }
    assert "user_text" not in properties and "author" not in properties


def test_space_propose_slims_full_module_state(monkeypatch):
    # Настоящий propose() возвращает всё состояние с history; наружу - только итог.
    def propose(space, project_id, *, base_revision, content, reason, author):
        return {
            "revision": 6,
            "user_text": USER_A,
            "agent_text": AGENT_A,
            "proposals": [{
                "id": "prop_1", "content": content, "reason": reason,
                "author": author, "base_revision": base_revision,
            }],
            "history": [{"revision": 5, "user_text": USER_A, "agent_text": AGENT_A, "author": "owner"}],
        }

    module = SimpleNamespace(is_available=lambda space: True, propose=propose)
    _install_module(monkeypatch, module)
    space = _space(FakeConversations({"ctx-a": {"project_id": "prj-1"}}), FakeStore(["prj-1"]))
    out = space.propose_project_instructions(
        "prj-1", base_revision=5, content="NEW AGENT BLOCK", reason="why", author_agent="engineer"
    )
    assert out == {"status": "proposed", "revision": 6, "proposal_id": "prop_1", "pending_proposals": 1}
    shown = repr(out)
    assert USER_A not in shown and AGENT_A not in shown and "NEW AGENT BLOCK" not in shown


async def test_propose_tool_maps_module_coded_errors():
    # CAS модуля: исключение с code="conflict", а не dict-ответ.
    class ConflictError(Exception):
        code = "conflict"

    def binding(project_id, *, base_revision, content, reason, author_agent):
        raise ConflictError("Instructions are at revision 9, not 3")

    factory = SimpleNamespace(project_instructions_propose=binding)
    out = await _propose(
        _tool_ctx(factory), project_id="prj-1", base_revision=3, content="NEW", reason="r"
    )
    assert out["code"] == "conflict" and out["isError"]
    assert "revision 9" in out["error"]


def test_per_turn_agent_is_separate_copy_and_cache_untouched():
    # create_agent отдаёт кешированный общий экземпляр: ход обязан работать
    # с отдельным клоном, иначе инструкции одного чата текут в агент другого.
    from agents import Agent

    cached = Agent(name="Engineer", instructions="CACHED-INSTRUCTIONS")
    cached._grid_agent_key = "engineer"
    cached._grid_skipped_models = [("model-x", "no key")]
    runner = _runner_with()

    turn_a = runner._per_turn_agent(cached)
    assert turn_a is not cached
    # Agent.clone() теряет динамические _grid_* атрибуты - они перенесены вручную.
    assert turn_a._grid_agent_key == "engineer"
    assert turn_a._grid_skipped_models == [("model-x", "no key")]
    turn_a.instructions = "TURN A"
    assert cached.instructions == "CACHED-INSTRUCTIONS"

    turn_b = runner._per_turn_agent(cached)
    turn_b.instructions = "TURN B"
    assert turn_b is not turn_a and turn_b is not cached
    assert turn_a.instructions == "TURN A"
    assert cached.instructions == "CACHED-INSTRUCTIONS"

    # Заглушка без clone (SimpleNamespace из streaming-тестов): copy.copy.
    fake = SimpleNamespace(instructions="CACHED", tools=[])
    turn_fake = runner._per_turn_agent(fake)
    assert turn_fake is not fake and turn_fake.instructions == "CACHED"
    turn_fake.instructions = "TURN"
    assert fake.instructions == "CACHED"


async def test_run_turn_installs_instructions_on_turn_copy_only(tmp_path):
    # Полный ход: create_agent возвращает один и тот же кешированный объект,
    # а снимки проектов у ходов разные. Запущенный агент каждого хода -
    # отдельный объект с инструкциями своего хода; кеш не тронут.
    from unittest.mock import AsyncMock, patch

    import agents as agents_module
    from agents import Agent

    from core.agent_factory import AgentFactory
    from core.config import Config

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
settings:
  default_agent: "test_agent"
  max_history: 5
  max_turns: 2
  agent_timeout: 30
  working_directory: "."
  config_directory: "."
  allow_path_override: true
  mcp_enabled: false
  agent_logging:
    enabled: false
providers:
  openai:
    name: "openai"
    base_url: "https://api.openai.com/v1"
models:
  gpt-4:
    name: "gpt-4"
    provider: "openai"
prompt_templates:
  base: |
    You are a helpful assistant.
agents:
  test_agent:
    name: "Test Agent"
    model: "gpt-4"
    tools: []
    base_prompt: "base"
    description: "Test agent"
""",
        encoding="utf-8",
    )
    factory = AgentFactory(Config(str(config_path)))
    cached = Agent(name="Test Agent", instructions="CACHED-INSTRUCTIONS")
    cached._grid_agent_key = "test_agent"
    cached._grid_skipped_models = []
    current = {"state": {"revision": 1, "user_text": USER_A, "agent_text": AGENT_A}}
    factory.project_instructions_snapshot = lambda cid: current["state"]
    seen = []

    class DummyStream:
        final_output = "done"

        async def stream_events(self):
            if False:
                yield

    class DummyRunner:
        @staticmethod
        def run_streamed(agent, message, context, max_turns, session, run_config=None):
            seen.append(agent)
            return DummyStream()

    with patch.object(factory, "create_agent", new=AsyncMock(return_value=cached)), patch.object(
        agents_module, "Runner", DummyRunner
    ):
        first = await factory.run_agent("test_agent", "hi", stream=True)
        current["state"] = {"revision": 2, "user_text": USER_B, "agent_text": AGENT_B}
        second = await factory.run_agent("test_agent", "again", stream=True)

    assert first.startswith("done") and second.startswith("done")
    assert len(seen) == 2
    assert seen[0] is not cached and seen[1] is not cached and seen[0] is not seen[1]
    assert USER_A in seen[0].instructions and USER_B not in seen[0].instructions
    assert USER_B in seen[1].instructions and USER_A not in seen[1].instructions
    assert seen[0]._grid_agent_key == "test_agent"
    assert cached.instructions == "CACHED-INSTRUCTIONS"


def test_guest_created_chat_gets_no_snapshot_and_no_propose(monkeypatch):
    # Реальная маркировка гостевого чата: create_topic публичной ссылки
    # открывает контекст в пространстве владельца с created_by_guest в
    # metadata; ветки наследуют корень. Снимка и предложения оттуда нет,
    # хотя project_id владельческий и стор проекта его находит.
    states = {"prj-1": {"revision": 5, "user_text": USER_A, "agent_text": AGENT_A}}
    calls = []
    _install_module(monkeypatch, _fake_module(states, calls))
    conversations = FakeConversations({
        "ctx-owner": {"root": "ctx-owner", "project_id": "prj-1"},
        "ctx-guest": {"root": "ctx-guest", "project_id": "prj-1", "created_by_guest": "Гость"},
        "ctx-guest-branch": {"root": "ctx-guest", "project_id": "prj-1"},
    })
    space = _space(conversations, FakeStore(["prj-1"]))

    assert space.project_instructions_for_context("ctx-owner") == {
        "revision": 5, "user_text": USER_A, "agent_text": AGENT_A
    }
    calls.clear()
    assert space.project_instructions_for_context("ctx-guest") is None
    assert space.project_instructions_for_context("ctx-guest-branch") is None
    assert calls == []
    with pytest.raises(ProjectUnavailable):
        space.propose_project_instructions(
            "prj-1", base_revision=5, content="X", reason="r",
            author_agent="engineer", context_id="ctx-guest",
        )
    assert calls == []
    # Владелецский контекст: предложение проходит как раньше.
    out = space.propose_project_instructions(
        "prj-1", base_revision=5, content="X", reason="r",
        author_agent="engineer", context_id="ctx-owner",
    )
    assert out["status"] == "proposed" and calls[-1][0] == "propose"


class _FlakyConversations(FakeConversations):
    # FakeConversations с управляемыми сбоями чтений привязки контекста:
    # fail_*_ids падают, пока self.fail, fail_once_ids - только первый раз
    # (транзиентный отказ стора, повторные чтения после него успешны).
    def __init__(self, data, fail_ids=(), fail_once_ids=(), fail_branch_root_ids=(), fail_has_ids=()):
        super().__init__(data)
        self.fail_ids = set(fail_ids)
        self.fail_once_ids = set(fail_once_ids)
        self.fail_branch_root_ids = set(fail_branch_root_ids)
        self.fail_has_ids = set(fail_has_ids)
        self.fail = True

    def has_context(self, context_id):
        if self.fail and context_id in self.fail_has_ids:
            raise RuntimeError("Временный отказ стора метаданных")
        return super().has_context(context_id)

    def branch_root(self, context_id):
        if self.fail and context_id in self.fail_branch_root_ids:
            raise RuntimeError("Временный отказ стора метаданных")
        return super().branch_root(context_id)

    def get_context_metadata(self, context_id):
        if self.fail and context_id in self.fail_once_ids:
            self.fail_once_ids.discard(context_id)
            raise RuntimeError("Временный отказ стора метаданных")
        if self.fail and context_id in self.fail_ids:
            raise RuntimeError("Временный отказ стора метаданных")
        return super().get_context_metadata(context_id)


def test_guest_check_store_failure_fails_closed(monkeypatch):
    # Временный отказ чтения метаданных корня гостевой ветки не должен
    # превращать проверку гостя в пропуск: ни снимка, ни pending-предложений
    # по обоим путям, а модуль инструкций при этом даже не спрашиваем.
    states = {"prj-1": {"revision": 5, "user_text": USER_A, "agent_text": AGENT_A}}
    calls = []
    _install_module(monkeypatch, _fake_module(states, calls))
    conversations = _FlakyConversations({
        "ctx-owner": {"root": "ctx-owner", "project_id": "prj-1"},
        "ctx-owner-branch": {"root": "ctx-owner", "project_id": "prj-1"},
        "ctx-guest": {"root": "ctx-guest", "project_id": "prj-1", "created_by_guest": "Гость"},
        "ctx-guest-branch": {"root": "ctx-guest", "project_id": "prj-1"},
        "ctx-orphan-branch": {"root": "ctx-missing-root", "project_id": "prj-1"},
    }, fail_ids={"ctx-guest"})
    space = _space(conversations, FakeStore(["prj-1"]))

    assert space.project_instructions_for_context("ctx-guest-branch") is None
    assert space.project_instructions_snapshot_for_context("ctx-guest-branch") is None
    # Ветка без подтверждённого корня в пространстве снимка тоже не даёт.
    assert space.project_instructions_for_context("ctx-orphan-branch") is None
    with pytest.raises(ProjectUnavailable):
        space.propose_project_instructions(
            "prj-1", base_revision=5, content="X", reason="r",
            author_agent="engineer", context_id="ctx-guest-branch",
        )
    with pytest.raises(ProjectUnavailable):
        space.propose_project_rule(
            "prj-1", base_revision=5, operation="create_rule", content="X", reason="r",
            author_agent="engineer", context_id="ctx-guest-branch",
        )
    # Неизвестный контекст подтвердить нельзя - предложение блокируется так же.
    with pytest.raises(ProjectUnavailable):
        space.propose_project_instructions(
            "prj-1", base_revision=5, content="X", reason="r",
            author_agent="engineer", context_id="ctx-missing",
        )
    with pytest.raises(ProjectUnavailable):
        space.propose_project_instructions(
            "prj-1", base_revision=5, content="X", reason="r",
            author_agent="engineer", context_id="ctx-orphan-branch",
        )
    assert calls == []

    # Штатные владельческие пути не сломаны: владелец и его ветка получают
    # снимок и проходят предложение; без context_id работает прежний
    # хост-путь фабрики.
    conversations.fail = False
    assert space.project_instructions_for_context("ctx-owner-branch") == {
        "revision": 5, "user_text": USER_A, "agent_text": AGENT_A
    }
    out = space.propose_project_instructions(
        "prj-1", base_revision=5, content="X", reason="r",
        author_agent="engineer", context_id="ctx-owner-branch",
    )
    assert out["status"] == "proposed" and calls[-1][0] == "propose"
    out = space.propose_project_instructions(
        "prj-1", base_revision=5, content="Y", reason="r", author_agent="engineer",
    )
    assert out["status"] == "proposed" and calls[-1][0] == "propose"

    # Сбои остальных чтений привязки (корень ветки, has_context) для
    # владельца тоже fail-closed - снимка и предложения нет, пока не починилось.
    calls_before = list(calls)
    conversations.fail = True
    conversations.fail_branch_root_ids = {"ctx-owner-branch"}
    assert space.project_instructions_for_context("ctx-owner-branch") is None
    with pytest.raises(ProjectUnavailable):
        space.propose_project_instructions(
            "prj-1", base_revision=5, content="X", reason="r",
            author_agent="engineer", context_id="ctx-owner-branch",
        )
    conversations.fail_branch_root_ids = set()
    conversations.fail_has_ids = {"ctx-owner-branch"}
    assert space.project_instructions_for_context("ctx-owner-branch") is None
    with pytest.raises(ProjectUnavailable):
        space.propose_project_instructions(
            "prj-1", base_revision=5, content="X", reason="r",
            author_agent="engineer", context_id="ctx-owner-branch",
        )
    assert calls == calls_before
    conversations.fail = False
    conversations.fail_has_ids = set()
    assert space.project_instructions_for_context("ctx-owner-branch") == {
        "revision": 5, "user_text": USER_A, "agent_text": AGENT_A
    }


def test_guest_check_transient_failure_once_does_not_leak_snapshot(monkeypatch):
    # Транзиентный сбой ровно первого чтения metadata корня гостя: повторные
    # чтения уже успешны и видят маркер. Прежний fail-open отдавал здесь
    # снимок гостевой ветке - повторный резолв project_id читал чистую ветку,
    # уже не перепроверяя маркер корня.
    states = {"prj-1": {"revision": 5, "user_text": USER_A, "agent_text": AGENT_A}}
    calls = []
    _install_module(monkeypatch, _fake_module(states, calls))
    conversations = _FlakyConversations({
        "ctx-guest": {"root": "ctx-guest", "project_id": "prj-1", "created_by_guest": "Гость"},
        "ctx-guest-branch": {"root": "ctx-guest", "project_id": "prj-1"},
    }, fail_once_ids={"ctx-guest"})
    space = _space(conversations, FakeStore(["prj-1"]))

    assert space.project_instructions_for_context("ctx-guest-branch") is None
    assert calls == []
    # Сбой прошёл: проверка снова видит маркер гостя обычным путём.
    assert space.project_instructions_for_context("ctx-guest-branch") is None
    with pytest.raises(ProjectUnavailable):
        space.propose_project_instructions(
            "prj-1", base_revision=5, content="X", reason="r",
            author_agent="engineer", context_id="ctx-guest-branch",
        )
    assert calls == []


def test_rule_propose_store_failure_fails_closed_and_owner_path_ok(tmp_path):
    # Точечный путь на настоящем реестре: пока metadata владельца не
    # читается, pending-предложения в реестре нет; после восстановления
    # чтения тот же владелецский вызов проходит как раньше.
    conversations = _FlakyConversations({
        "ctx-a": {"root": "ctx-a", "project_id": "prj-1"},
    }, fail_ids={"ctx-a"})
    registry, space = _real_registry_space(tmp_path, conversations)

    with pytest.raises(ProjectUnavailable):
        space.propose_project_rule(
            "prj-1", base_revision=0, operation="create_rule", content=AGENT_A,
            reason="r", author_agent="engineer", context_id="ctx-a",
        )
    state = registry.read_registry(space, "prj-1")
    assert (state.get("proposals") or []) == []

    conversations.fail = False
    out = space.propose_project_rule(
        "prj-1", base_revision=0, operation="create_rule", content=AGENT_A,
        reason="r", author_agent="engineer", context_id="ctx-a",
    )
    assert out["status"] == "proposed" and out["pending_proposals"] == 1
    state = registry.read_registry(space, "prj-1")
    assert len(state.get("proposals") or []) == 1


async def test_propose_tool_passes_turn_context_id_to_binding_when_supported():
    calls = []

    def binding(project_id, *, base_revision, content, reason, author_agent, context_id=None):
        calls.append(context_id)
        return {"status": "proposed", "revision": base_revision}

    ctx = SimpleNamespace(context=SimpleNamespace(
        factory=SimpleNamespace(project_instructions_propose=binding),
        user_id="user-1", agent_id="engineer", context_id="ctx-guest",
    ))
    out = await _propose(
        ctx, project_id="prj-1", base_revision=0, content="NEW", reason="r"
    )
    assert out["status"] == "proposed" and calls == ["ctx-guest"]


async def test_initial_proposal_on_fresh_project_revision_zero(tmp_path):
    # Стартовая цепочка на настоящем модуле: у свежего проекта ревизия 0,
    # снимок хода пуст, а предложение с base_revision=0 принимается
    # (и не применяется: agent_text пустой, пока владелец не утвердит).
    sys.modules.pop("web_chat.project_instructions", None)
    import web_chat.project_instructions as instructions_module

    space = _space(
        FakeConversations({"ctx-a": {"root": "ctx-a", "project_id": "prj-1"}}),
        FakeStore(["prj-1"]),
    )
    space.layout = None
    space.encryption = None
    space.workspace_path = tmp_path / "ws"
    space.project_instructions_path = str(tmp_path / "project_instructions.sqlite")

    assert space.project_instructions_for_context("ctx-a") == {
        "revision": 0, "user_text": "", "agent_text": ""
    }

    factory = SimpleNamespace(project_instructions_propose=space.propose_project_instructions)
    ctx = SimpleNamespace(context=SimpleNamespace(
        factory=factory, user_id="user-1", agent_id="engineer", context_id="ctx-a",
    ))
    out = await _propose(
        ctx, project_id="prj-1", base_revision=0,
        content="АГЕНТСКИЙ БЛОК v1", reason="старт проекта",
    )
    assert out["status"] == "proposed" and out["revision"] == 0
    assert out["pending_proposals"] == 1 and out["proposal_id"]

    state = instructions_module.read_state(space, "prj-1")
    assert state["revision"] == 0 and state["agent_text"] == "" and state["user_text"] == ""
    assert len(state["proposals"]) == 1
    proposal = state["proposals"][0]
    assert proposal["content"] == "АГЕНТСКИЙ БЛОК v1"
    assert proposal["reason"] == "старт проекта"
    assert proposal["author"] == "agent:engineer"
    assert proposal["base_revision"] == 0
    # Предложение ещё не применено: следующий снимок по-прежнему пуст на ревизии 0.
    assert space.project_instructions_for_context("ctx-a") == {
        "revision": 0, "user_text": "", "agent_text": ""
    }


def _real_registry_space(tmp_path, conversations=None):
    # Настоящие модули без остатков фейковых подмен соседних тестов: реестр
    # обязан привязаться к настоящему legacy, иначе снапшот уйдёт в fallback.
    sys.modules.pop("web_chat.instruction_registry", None)
    sys.modules.pop("web_chat.project_instructions", None)
    import web_chat.instruction_registry as registry

    space = _space(
        conversations or FakeConversations({"ctx-a": {"root": "ctx-a", "project_id": "prj-1"}}),
        FakeStore(["prj-1"]),
    )
    space.layout = None
    space.encryption = None
    space.workspace_path = tmp_path / "ws"
    space.project_instructions_path = str(tmp_path / "project_instructions.sqlite")
    return registry, space


def _owner_action(registry, space, **kwargs):
    return registry.apply_registry_action(space, "prj-1", **kwargs)


def test_snapshot_applies_only_active_registry_rules(tmp_path):
    # Снимок хода собирается из опубликованных активных правил реестра:
    # disabled правило владельца и заархивированное агентом в него не попадают.
    registry, space = _real_registry_space(tmp_path)
    created = _owner_action(registry, space, action="create_rule", base_revision=0, content=USER_A)
    user_rule = created["rules"][0]["id"]
    disabled = _owner_action(registry, space, action="create_rule", base_revision=1, content=USER_B)
    disabled_rule = next(r["id"] for r in disabled["rules"] if r["id"] != user_rule)
    state = _owner_action(
        registry, space, action="update_rule", base_revision=2, rule_id=disabled_rule, enabled=False
    )
    assert space.project_instructions_for_context("ctx-a") == {
        "revision": state["revision"], "user_text": USER_A, "agent_text": ""
    }

    def _agent_create(revision, content):
        proposed = registry.propose_rule(
            space, "prj-1", base_revision=revision, operation="create_rule",
            content=content, author="agent:engineer", reason="r",
        )
        accepted = _owner_action(
            registry, space, action="accept", base_revision=revision,
            proposal_id=proposed["proposals"][-1]["id"],
        )
        return accepted

    state = _agent_create(3, AGENT_A)
    state = _agent_create(state["revision"], AGENT_B)
    archived_rule = next(r["id"] for r in state["rules"] if r["content"] == AGENT_B)
    proposed = registry.propose_rule(
        space, "prj-1", base_revision=state["revision"], operation="archive_rule",
        rule_id=archived_rule, author="agent:engineer", reason="устарело",
    )
    state = _owner_action(
        registry, space, action="accept", base_revision=state["revision"],
        proposal_id=proposed["proposals"][-1]["id"],
    )
    snapshot = space.project_instructions_for_context("ctx-a")
    assert snapshot == {"revision": state["revision"], "user_text": USER_A, "agent_text": AGENT_A}
    assert USER_B not in snapshot["user_text"] and AGENT_B not in snapshot["agent_text"]


async def test_tool_punctual_create_update_archive_on_real_registry(tmp_path):
    # Полная цепочка тула над настоящим реестром: предложение -> принятие
    # владельцем -> снимок следующего хода; stale и гостю - отказы.
    registry, space = _real_registry_space(tmp_path, FakeConversations({
        "ctx-a": {"root": "ctx-a", "project_id": "prj-1"},
        "ctx-guest": {"root": "ctx-guest", "project_id": "prj-1", "created_by_guest": "Гость"},
    }))
    factory = SimpleNamespace(
        project_instructions_propose_rule=space.propose_project_rule,
        project_instructions_propose=space.propose_project_instructions,
    )

    def tool_ctx(context_id="ctx-a"):
        return SimpleNamespace(context=SimpleNamespace(
            factory=factory, user_id="user-1", agent_id="engineer", context_id=context_id,
        ))

    def accept(revision, proposal_id):
        return _owner_action(registry, space, action="accept", base_revision=revision, proposal_id=proposal_id)

    out = await _propose(tool_ctx(), project_id="prj-1", base_revision=0, operation="create_rule",
                         content=AGENT_A, title="Агентское", reason="старт")
    assert out["status"] == "proposed" and out["operation"] == "create_rule" and out["revision"] == 0
    assert out["proposal_id"] and out["rule_id"] and out["pending_proposals"] == 1
    # Предложение не применено: в снимке хода агентского блока ещё нет.
    assert space.project_instructions_for_context("ctx-a")["agent_text"] == ""
    rule_id = out["rule_id"]
    state = accept(0, out["proposal_id"])
    assert space.project_instructions_for_context("ctx-a") == {
        "revision": state["revision"], "user_text": "", "agent_text": AGENT_A
    }

    out = await _propose(tool_ctx(), project_id="prj-1", base_revision=1, operation="update_rule",
                         rule_id=rule_id, content=AGENT_B, reason="правка")
    assert out["status"] == "proposed" and out["rule_id"] == rule_id
    state = accept(1, out["proposal_id"])
    snapshot = space.project_instructions_for_context("ctx-a")
    assert snapshot["agent_text"] == AGENT_B and AGENT_A not in snapshot["agent_text"]

    out = await _propose(tool_ctx(), project_id="prj-1", base_revision=2, operation="archive_rule",
                         rule_id=rule_id, reason="устарело")
    assert out["status"] == "proposed" and out["operation"] == "archive_rule"
    state = accept(2, out["proposal_id"])
    assert space.project_instructions_for_context("ctx-a") == {
        "revision": state["revision"], "user_text": "", "agent_text": ""
    }

    # Устаревшая ревизия и несуществующее правило: отказы, предложений не плодится.
    stale = await _propose(tool_ctx(), project_id="prj-1", base_revision=1, operation="update_rule",
                           rule_id=rule_id, content="поздно", reason="r")
    assert stale["code"] == "conflict" and stale["isError"]
    ghost = await _propose(tool_ctx(), project_id="prj-1", base_revision=3, operation="archive_rule",
                           rule_id="rule-ghost", reason="r")
    assert ghost["code"] == "not_found" and ghost["isError"]
    assert registry.read_registry(space, "prj-1")["proposals"] == []

    # Гостевой чат: создан владельцем проекта, но маркирован created_by_guest -
    # ни снимка, ни предложения.
    assert space.project_instructions_for_context("ctx-guest") is None
    guest = await _propose(tool_ctx("ctx-guest"), project_id="prj-1", base_revision=3,
                           operation="create_rule", content=AGENT_A, reason="r")
    assert guest["code"] == "unavailable" and guest["isError"]
    assert registry.read_registry(space, "prj-1")["proposals"] == []


async def test_tool_punctual_binding_selection_and_validation():
    calls = []

    def rule_binding(project_id, *, base_revision, operation, reason, author_agent, **kwargs):
        calls.append({"project_id": project_id, "base_revision": base_revision,
                      "operation": operation, "reason": reason,
                      "author_agent": author_agent, **kwargs})
        return {"status": "proposed", "operation": operation, "revision": base_revision}

    factory = SimpleNamespace(project_instructions_propose_rule=rule_binding)
    out = await _propose(_tool_ctx(factory), project_id="prj-1", base_revision=4,
                         operation="update", rule_id="rule-1", title="Новый заголовок", reason="r")
    assert out["status"] == "proposed"
    # Алиас нормализован, title-only правка content не тащит, автор - из контекста.
    assert calls[-1]["operation"] == "update_rule" and calls[-1]["rule_id"] == "rule-1"
    assert calls[-1]["title"] == "Новый заголовок" and "content" not in calls[-1]
    assert calls[-1]["author_agent"] == "engineer"

    out = await _propose(_tool_ctx(factory), project_id="prj-1", base_revision=4,
                         operation="archive", rule_id="rule-1", content="лишний", reason="r")
    assert calls[-1]["operation"] == "archive_rule" and "content" not in calls[-1]

    before = len(calls)
    for arguments, code in [
        ({"operation": "create_rule"}, "invalid"),
        ({"operation": "update_rule", "content": "x"}, "invalid"),
        ({"operation": "archive_rule"}, "invalid"),
        ({"operation": "delete_rule", "rule_id": "rule-1"}, "invalid"),
        ({"operation": "update_rule", "rule_id": "rule-1"}, "invalid"),
    ]:
        out = await _propose(_tool_ctx(factory), project_id="prj-1", base_revision=4, reason="r", **arguments)
        assert out["code"] == code and out["isError"], arguments
    assert len(calls) == before

    # Только прежний whole-block binding без operation: точечный вызов недоступен
    # и в binding не уходит, а прежняя форма без operation работает как раньше.
    legacy_calls = []

    def legacy_binding(project_id, *, base_revision, content, reason, author_agent):
        legacy_calls.append(content)
        return {"status": "proposed", "revision": base_revision}

    legacy_factory = SimpleNamespace(project_instructions_propose=legacy_binding)
    out = await _propose(_tool_ctx(legacy_factory), project_id="prj-1", base_revision=1,
                         operation="create_rule", content="NEW", reason="r")
    assert out["code"] == "unavailable" and legacy_calls == []
    out = await _propose(_tool_ctx(legacy_factory), project_id="prj-1", base_revision=1,
                         content="ЦЕЛИКОМ", reason="r")
    assert out["status"] == "proposed" and legacy_calls == ["ЦЕЛИКОМ"]
