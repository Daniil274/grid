"""Наблюдаемость доставки инструкций проекта: метаданные включения в запрос.

События фиксируются в момент Runner-вызова реальных путей (root turn,
run_agent_object, configured delegate, broker delegate) и описывают только
включение секции снимка в инструкции агента этого запроса — не соблюдение
моделью. Текстов правил, заголовков и их id в событиях/хранилище/API быть
не должно; доступ к чтению — только владелец пространства (current_space).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from core.instruction_snapshot import (
    ProjectInstructionsSnapshot,
    build_delivery_event,
    record_instruction_delivery,
)
from tests.test_instruction_snapshot_delivery import (  # noqa: F401
    _CaptureRunner,
    _CaptureStream,
    KNOWLEDGE_OK,
    _broker_snapshot,
    _runtime_factory,
    _snapshot,
    AGENT_CHILD,
    CHILD_OK,
    ROOT_ONLY,
    ROOT_AGENT,
    OTHER_OK,
    SYSTEM_MAIN,
    runtime,
)
from web_chat import instruction_delivery as delivery_store
from web_chat.instruction_delivery import read_deliveries, record_delivery
from web_chat.project_instructions_api import register_project_instructions_routes
from web_chat.projects import ProjectStore

MARKERS = (ROOT_ONLY, CHILD_OK, AGENT_CHILD, KNOWLEDGE_OK, "SECOND-TURN-MARKER")


class _Space:
    """Лёгкое пространство владельца: настоящий ProjectStore, больше ничего."""

    def __init__(self, root: Path, user_id: str = "owner-1") -> None:
        self.user_id = user_id
        root.mkdir(parents=True, exist_ok=True)
        self.conversations_path = root / "conversations.json"
        self.project_store = ProjectStore(root / "projects.json")

    def record_project_instruction_delivery(self, event) -> None:
        # Тот же приёмник, что ставит UserSpace на фабрики пространства.
        record_delivery(self, event)


def _client(space) -> TestClient:
    app = FastAPI()
    api = APIRouter()

    async def current_space():
        yield space

    register_project_instructions_routes(api, current_space)
    app.include_router(api)
    return TestClient(app)


def _event(**overrides):
    event = {
        "kind": "project_instructions_delivery",
        "ts": "2026-12-28T00:00:00+00:00",
        "path": "root_turn",
        "project_id": "prj-x",
        "revision": 7,
        "system_key": "main",
        "agent_key": "test_agent",
        "context_id": "ctx-1",
        "run_id": "run-1",
        "parent_run_id": "",
        "attempt": 0,
        "included": True,
        "reason": "",
        "rules_expected": 2,
        "rules_included": 2,
        "rules_user": 1,
        "rules_agent": 1,
        "section_chars": 42,
    }
    event.update(overrides)
    return event


# -- реальные точки входа: root ---------------------------------------------------


@pytest.mark.asyncio
async def test_root_turn_event_is_inclusion_metadata_only(tmp_path, monkeypatch):
    factory, _cached = _runtime_factory(tmp_path, monkeypatch)
    snapshot = _snapshot()
    events = []
    factory.project_instructions_snapshot = lambda context_id: snapshot
    factory.project_instructions_delivery_sink = events.append

    assert await factory.run_agent("test_agent", "hello", stream=True) == "ok"

    assert len(events) == 1
    event = events[0]
    assert event["path"] == "root_turn" and event["included"] is True
    assert event["reason"] == "" and event["attempt"] == 0
    assert event["project_id"] == "prj-synth" and event["revision"] == 7
    assert event["system_key"] == SYSTEM_MAIN and event["agent_key"] == "test_agent"
    assert event["context_id"] and event["run_id"]
    # Корень: все 5 правил снимка (3 пользовательских, 2 агентских).
    assert event["rules_expected"] == 5 and event["rules_included"] == 5
    assert event["rules_user"] == 3 and event["rules_agent"] == 2
    assert event["section_chars"] > 0
    assert all(marker not in json.dumps(event) for marker in MARKERS)


@pytest.mark.asyncio
async def test_root_correction_retry_records_each_attempt(tmp_path, monkeypatch):
    factory, _cached = _runtime_factory(tmp_path, monkeypatch)
    events = []
    factory.project_instructions_snapshot = lambda context_id: _snapshot()
    factory.project_instructions_delivery_sink = events.append
    _CaptureRunner.outputs = ["<tool_call><function=beads_show></function></tool_call>", "ok-2"]

    assert await factory.run_agent("test_agent", "hello", stream=True) == "ok-2"

    # Каждый фактический запрос модели — отдельное событие с пином хода.
    assert len(_CaptureRunner.calls) == 2
    assert len(events) == 2
    # Correction-retry — второй запрос внутри той же попытки хода: attempt
    # тот же (как retry_count в журнале), но событие отдельное на запрос.
    assert [e["attempt"] for e in events] == [0, 0]
    assert all(e["path"] == "root_turn" and e["included"] is True for e in events)
    assert all(e["revision"] == 7 for e in events)
    assert all(marker not in json.dumps(e) for e in events for marker in MARKERS)


@pytest.mark.asyncio
async def test_root_without_snapshot_records_nothing(tmp_path, monkeypatch):
    factory, _cached = _runtime_factory(tmp_path, monkeypatch)
    events = []
    factory.project_instructions_delivery_sink = events.append

    assert await factory.run_agent("test_agent", "hello", stream=True) == "ok"
    assert events == []


@pytest.mark.asyncio
async def test_sink_failure_never_breaks_run_and_logs_only_error_type(
    tmp_path, monkeypatch, caplog
):
    factory, _cached = _runtime_factory(tmp_path, monkeypatch)
    factory.project_instructions_snapshot = lambda context_id: _snapshot()

    def broken_sink(event):
        raise RuntimeError("SINK-EXC-MARKER")

    factory.project_instructions_delivery_sink = broken_sink
    with caplog.at_level(logging.INFO, logger="grid.project_instruction_delivery"):
        assert await factory.run_agent("test_agent", "hello", stream=True) == "ok"

    # Ни текст исключения приёмника, ни тексты правил в лог не попадают.
    assert "SINK-EXC-MARKER" not in caplog.text
    assert all(marker not in caplog.text for marker in MARKERS)
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "grid.project_instruction_delivery" and r.levelno >= logging.WARNING
    ]
    assert warnings and "RuntimeError" in warnings[0]
    infos = [
        r.getMessage()
        for r in caplog.records
        if r.name == "grid.project_instruction_delivery" and r.levelno == logging.INFO
    ]
    assert any('"path": "root_turn"' in message for message in infos)


@pytest.mark.asyncio
async def test_without_sink_event_goes_to_dedicated_logger_only(
    tmp_path, monkeypatch, caplog
):
    factory, _cached = _runtime_factory(tmp_path, monkeypatch)
    factory.project_instructions_snapshot = lambda context_id: _snapshot()

    with caplog.at_level(logging.INFO, logger="grid.project_instruction_delivery"):
        assert await factory.run_agent("test_agent", "hello", stream=True) == "ok"

    infos = [
        r.getMessage()
        for r in caplog.records
        if r.name == "grid.project_instruction_delivery" and r.levelno == logging.INFO
    ]
    assert len(infos) == 1 and '"path": "root_turn"' in infos[0]
    assert all(marker not in infos[0] for marker in MARKERS)


# -- точная семантика события (unit) -----------------------------------------------


def _ctx(**overrides):
    context = SimpleNamespace(
        system_key=SYSTEM_MAIN, context_id="ctx-1", run_id="run-1", parent_run_id="run-0"
    )
    for key, value in overrides.items():
        setattr(context, key, value)
    return context


def test_delivery_event_without_snapshot_or_applicable_rules():
    agent = SimpleNamespace(name="a", instructions="BASE")
    assert build_delivery_event(None, path="x", agent=agent, context=_ctx()) is None
    assert build_delivery_event("garbage", path="x", agent=agent, context=_ctx()) is None

    empty = ProjectInstructionsSnapshot(project_id="prj-synth", revision=1)
    event = build_delivery_event(empty, path="run_agent_object", agent=agent, context=_ctx())
    assert event["included"] is False and event["reason"] == "no_applicable_rules"
    assert event["rules_expected"] == 0 and event["rules_included"] == 0
    assert event["section_chars"] == 0

    # record_* без снимка молчит и не падает даже на мусоре.
    events = []
    record_instruction_delivery(
        SimpleNamespace(project_instructions_delivery_sink=events.append),
        "garbage",
        path="x",
        agent=agent,
        context=_ctx(),
    )
    assert events == []


def test_delivery_event_requires_section_in_instructions():
    snapshot = _snapshot()
    # Снимок есть, применимые правила есть, а секции в инструкциях нет.
    agent = SimpleNamespace(name="a", instructions="BASE")
    # Внутренний исполнитель ожидает корневую форму: весь активный снимок.
    event = build_delivery_event(
        snapshot, path="run_agent_object", agent=agent, context=_ctx(),
        prefer_root=True,
    )
    assert event["included"] is False and event["reason"] == "section_not_in_instructions"
    # Ожидаемая форма для внутреннего исполнителя — все 5 правил снимка.
    assert event["rules_expected"] == 5 and event["rules_included"] == 0
    assert event["rules_user"] == 0 and event["rules_agent"] == 0
    assert event["section_chars"] == 0
    assert event["parent_run_id"] == "run-0" and event["attempt"] is None
    # Межсистемный получатель (system_delegate) по умолчанию ждёт фильтр
    # явной аудитории: для sys-main это 1 user + 1 agent, не весь снимок.
    broker_event = build_delivery_event(
        snapshot, path="system_delegate", agent=agent, context=_ctx())
    assert broker_event["rules_expected"] == 2
    assert broker_event["included"] is False and broker_event["reason"] == "section_not_in_instructions"

    # Фактически в инструкциях корневая форма — включение засчитано по факту.
    rooted = SimpleNamespace(
        name="a", instructions="BASE\n\n" + (snapshot.render_root() or "")
    )
    found = build_delivery_event(
        snapshot, path="run_agent_object", agent=rooted, context=_ctx(),
        prefer_root=True, attempt=True,
    )
    assert found["included"] is True and found["reason"] == ""
    assert found["rules_included"] == 5 and found["rules_expected"] == 5
    assert found["attempt"] is None  # bool не считается номером попытки
    assert build_delivery_event(
        snapshot, path="x", agent=rooted, context=_ctx(), attempt=3
    )["attempt"] == 3


# -- реальные точки входа: run_agent_object (dynamic/background) -------------------


def _obs_factory(tmp_path, monkeypatch):
    """Фабрика из _runtime_factory плюс in-memory сессии SDK (без файлов)."""
    from agents import SQLiteSession

    factory, _cached = _runtime_factory(tmp_path, monkeypatch)
    sessions = {}
    factory._get_agent_session = lambda agent_key, context_id: sessions.setdefault(
        (agent_key, context_id), SQLiteSession(f"obs-{agent_key}-{context_id}")
    )
    return factory


class _FinishedStream:
    def __init__(self, text="done"):
        self.final_output = text
        self.new_items = []
        self.context_wrapper = SimpleNamespace(
            usage=SimpleNamespace(requests=1, input_tokens=10, output_tokens=5)
        )

    async def stream_events(self):
        yield SimpleNamespace(
            type="response.output_text.delta",
            item=SimpleNamespace(type="message"),
            delta=self.final_output,
        )


class _TurnLimitStream:
    final_output = None
    new_items = [
        SimpleNamespace(type="tool_call_item", raw_item=SimpleNamespace(name="web_fetch"))
    ]
    context_wrapper = SimpleNamespace(
        usage=SimpleNamespace(requests=4, input_tokens=900, output_tokens=40)
    )

    async def stream_events(self):
        from agents.exceptions import MaxTurnsExceeded

        raise MaxTurnsExceeded("Max turns (4) exceeded")
        yield  # pragma: no cover


class _ObsRunner:
    calls = []
    mode = "finished"

    @classmethod
    def run_streamed(cls, **kwargs):
        cls.calls.append(kwargs)
        if cls.mode == "turn_limit" and len(cls.calls) == 1:
            return _TurnLimitStream()
        return _FinishedStream()


def _use_obs_runner(monkeypatch, mode="finished"):
    import agents as agents_module

    _ObsRunner.calls = []
    _ObsRunner.mode = mode
    monkeypatch.setattr(agents_module, "Runner", _ObsRunner)


@pytest.mark.asyncio
async def test_run_agent_object_records_included_root_section(tmp_path, monkeypatch):
    from agents import Agent

    factory = _obs_factory(tmp_path, monkeypatch)
    _use_obs_runner(monkeypatch)
    snapshot = _snapshot()
    events = []
    factory.project_instructions_delivery_sink = events.append
    root = snapshot.render_root() or ""
    agent = Agent(name="executor-x", instructions=f"ROLE\n\n{root}")

    outcome = await factory.run_agent_object(
        agent,
        "task",
        context_id="ctx-obs-1",
        run_id="run-obs-1",
        parent_run_id="run-parent-1",
        project_instructions_snapshot=snapshot,
    )

    assert outcome.text == "done"
    assert len(events) == 1
    event = events[0]
    assert event["path"] == "run_agent_object" and event["included"] is True
    assert event["attempt"] == 0 and event["run_id"] == "run-obs-1"
    assert event["parent_run_id"] == "run-parent-1"
    assert event["context_id"] == "ctx-obs-1" and event["system_key"] == SYSTEM_MAIN
    assert event["agent_key"] == "executor-x"
    # Внутренний исполнитель: весь активный снимок независимо от аудитории.
    assert event["rules_expected"] == 5 and event["rules_included"] == 5
    assert event["rules_user"] == 3 and event["rules_agent"] == 2
    assert event["section_chars"] == len(root)
    assert all(marker not in json.dumps(event) for marker in MARKERS)


@pytest.mark.asyncio
async def test_run_agent_object_without_section_or_snapshot(tmp_path, monkeypatch):
    from agents import Agent

    factory = _obs_factory(tmp_path, monkeypatch)
    _use_obs_runner(monkeypatch)
    events = []
    factory.project_instructions_delivery_sink = events.append
    plain = Agent(name="executor-plain", instructions="ROLE")

    # Снимок в контексте, но секция в инструкции агента не попала.
    await factory.run_agent_object(
        plain, "task", context_id="ctx-obs-2", project_instructions_snapshot=_snapshot()
    )
    assert len(events) == 1
    assert events[0]["included"] is False
    assert events[0]["reason"] == "section_not_in_instructions"
    assert events[0]["rules_expected"] == 5 and events[0]["rules_included"] == 0

    # Без снимка в контексте события нет вовсе.
    events.clear()
    await factory.run_agent_object(plain, "task", context_id="ctx-obs-3")
    assert events == []


class _FlakyOnceStream:
    def __init__(self, fail: bool):
        self.fail = fail
        self.final_output = None if fail else "done"
        self.new_items = []
        self.context_wrapper = SimpleNamespace(
            usage=SimpleNamespace(requests=1, input_tokens=10, output_tokens=5)
        )

    async def stream_events(self):
        if self.fail:
            raise RuntimeError("synthetic transient outage")
        yield SimpleNamespace(
            type="response.output_text.delta",
            item=SimpleNamespace(type="message"),
            delta=self.final_output,
        )


@pytest.mark.asyncio
async def test_run_agent_object_retry_records_each_attempt_with_root_section(
    tmp_path, monkeypatch
):
    # Повтор после сбоя: каждый фактический запрос Runner получает ту же
    # полную корневую секцию снимка и отдельное событие с номером попытки.
    import agents as agents_module
    from agents import Agent

    import core.factory.turns as turns_module

    factory = _obs_factory(tmp_path, monkeypatch)
    calls = []

    class _RetryRunner:
        @classmethod
        def run_streamed(cls, **kwargs):
            calls.append(kwargs)
            return _FlakyOnceStream(fail=len(calls) == 1)

    monkeypatch.setattr(agents_module, "Runner", _RetryRunner)
    monkeypatch.setattr(turns_module, "retry_backoff_seconds", lambda _n: 0)
    monkeypatch.setattr(turns_module, "is_retriable", lambda _exc: True)
    snapshot = _snapshot()
    events = []
    factory.project_instructions_delivery_sink = events.append
    root = snapshot.render_root() or ""
    agent = Agent(name="executor-retry", instructions=f"ROLE\n\n{root}")

    outcome = await factory.run_agent_object(
        agent, "task", context_id="ctx-obs-retry",
        project_instructions_snapshot=snapshot,
    )

    assert outcome.text == "done"
    assert len(calls) == 2
    assert all(call["starting_agent"].instructions.endswith(root) for call in calls)
    assert [e["attempt"] for e in events] == [0, 1]
    assert all(e["included"] is True and e["rules_included"] == 5 for e in events)


@pytest.mark.asyncio
async def test_turn_limit_report_is_a_separate_delivery_event(tmp_path, monkeypatch):
    from agents import Agent

    factory = _obs_factory(tmp_path, monkeypatch)
    _use_obs_runner(monkeypatch, mode="turn_limit")
    snapshot = _snapshot()
    events = []
    factory.project_instructions_delivery_sink = events.append
    root = snapshot.render_root() or ""
    agent = Agent(name="executor-rl", instructions=f"ROLE\n\n{root}")

    outcome = await factory.run_agent_object(
        agent,
        "task",
        context_id="ctx-obs-4",
        project_instructions_snapshot=snapshot,
        max_turns=4,
    )

    assert outcome.stopped == "max_turns"
    # Отчёт после лимита — отдельный фактический запрос того же агента.
    assert [e["path"] for e in events] == ["run_agent_object", "turn_limit_report"]
    assert all(e["included"] is True for e in events)
    assert all(e["rules_included"] == 5 for e in events)
    assert events[1]["attempt"] is None
    assert all(marker not in json.dumps(e) for e in events for marker in MARKERS)


# -- реальные точки входа: configured delegate --------------------------------------


def _configured_setup(monkeypatch):
    from unittest.mock import AsyncMock

    from tests.test_tracker_handoff import agent_tool_context, agent_tool_factory, prepared, outcome
    from core.factory.auto_run import DONE

    factory = agent_tool_factory(prepared("prepared-ctx", [outcome("beads_show", DONE, "")]))
    factory.config.get_agent_timeout = lambda _k: 0
    factory.config.get_max_turns = lambda _k: 0
    factory._run_config = lambda *a, **k: None
    factory._consume_stream = AsyncMock()
    factory.system_key = SYSTEM_MAIN
    factory._resolve_init_tool_pool = AsyncMock(return_value={})
    snapshot = _snapshot()
    parent = agent_tool_context(factory)
    parent.context.project_instructions_snapshot = snapshot
    parent.context.system_key = SYSTEM_MAIN
    captured = {}

    class _Runner:
        def run_streamed(self, starting_agent=None, context=None, **_kw):
            captured["agent"] = starting_agent
            captured["context"] = context
            return SimpleNamespace(final_output="child-done")

    monkeypatch.setattr("core.factory.tools.get_runner", lambda: _Runner())
    events = []
    factory.project_instructions_delivery_sink = events.append
    cached = SimpleNamespace(name="worker", tools=[], instructions="BASE")
    tool = factory._create_context_aware_agent_tool("worker", cached, "call_worker", "hand a task")
    return factory, tool, parent, captured, events


@pytest.mark.asyncio
async def test_configured_delegate_records_delivery_at_run(monkeypatch):
    _factory, tool, parent, captured, events = _configured_setup(monkeypatch)

    out = await tool.on_invoke_tool(
        parent,
        json.dumps({
            "input": "do the task",
            "init_tools": json.dumps([{"name": "beads_show", "parameters": {}}]),
        }),
    )

    assert out == "child-done"
    for marker in (ROOT_ONLY, CHILD_OK, AGENT_CHILD, OTHER_OK, ROOT_AGENT):
        assert marker in captured["agent"].instructions
    assert len(events) == 1
    event = events[0]
    assert event["path"] == "configured_delegate" and event["included"] is True
    assert event["agent_key"] == "worker" and event["system_key"] == SYSTEM_MAIN
    assert event["rules_expected"] == 5 and event["rules_included"] == 5
    assert event["rules_user"] == 3 and event["rules_agent"] == 2
    assert event["context_id"] == captured["context"].context_id
    assert all(marker not in json.dumps(event) for marker in MARKERS)


@pytest.mark.asyncio
async def test_configured_delegate_init_failure_records_nothing(monkeypatch):
    factory, tool, parent, captured, events = _configured_setup(monkeypatch)
    # Обязательная подготовка отказала: модель не стартует, события нет.
    factory._execute_init_tools.return_value = SimpleNamespace(
        ok=False, failure_report=lambda *a, **k: "synthetic init failure"
    )

    out = await tool.on_invoke_tool(
        parent,
        json.dumps({
            "input": "do the task",
            "init_tools": json.dumps([{"name": "beads_show", "parameters": {}}]),
        }),
    )

    assert "did not start" in out
    assert captured == {}
    assert events == []


# -- реальные точки входа: broker delegate -------------------------------------------


@pytest.mark.asyncio
async def test_broker_delivery_event_goes_to_recipient_sink(runtime):
    parent = runtime.parent
    parent.project_instructions_snapshot = _broker_snapshot()
    parent.system_key = "main"
    recipient_events, caller_events = [], []
    runtime.factories["knowledge"].project_instructions_delivery_sink = recipient_events.append
    runtime.factories["main"].project_instructions_delivery_sink = caller_events.append

    await runtime.broker.delegate("main", "knowledge", "do a subtask", parent)

    # Приёмник получателя — первый по очереди; вызывающий не получает копию.
    assert caller_events == []
    assert len(recipient_events) == 1
    event = recipient_events[0]
    child_ctx = runtime.calls[0]["context"]
    assert event["path"] == "system_delegate" and event["included"] is True
    assert event["system_key"] == "knowledge" and event["agent_key"] == "reader"
    assert event["context_id"] == child_ctx.context_id
    assert event["context_id"] != parent.context_id
    assert event["project_id"] == "prj-synth" and event["revision"] == 3
    assert event["rules_expected"] == 1 and event["rules_included"] == 1
    assert event["rules_user"] == 1 and event["rules_agent"] == 0
    assert all(marker not in json.dumps(event) for marker in MARKERS)


@pytest.mark.asyncio
async def test_broker_without_applicable_rules_records_not_included(runtime):
    parent = runtime.parent
    # У снимка нет правил с аудиторией knowledge: доставлять нечего.
    parent.project_instructions_snapshot = _snapshot()
    parent.system_key = "main"
    events = []
    runtime.factories["knowledge"].project_instructions_delivery_sink = events.append

    await runtime.broker.delegate("main", "knowledge", "do a subtask", parent)

    assert runtime.calls[0]["context"].project_instructions_snapshot is None
    assert len(events) == 1
    event = events[0]
    assert event["path"] == "system_delegate" and event["included"] is False
    assert event["reason"] == "no_applicable_rules"
    assert event["rules_expected"] == 0 and event["rules_included"] == 0


@pytest.mark.asyncio
async def test_broker_guest_run_records_not_included(runtime):
    parent = runtime.parent
    parent.project_instructions_snapshot = _broker_snapshot()
    parent.system_key = "main"
    parent.metadata = {"created_by_guest": "Гость"}
    events = []
    runtime.factories["knowledge"].project_instructions_delivery_sink = events.append

    await runtime.broker.delegate("main", "knowledge", "do a subtask", parent)

    assert runtime.calls[0]["context"].project_instructions_snapshot is None
    assert len(events) == 1
    event = events[0]
    assert event["included"] is False and event["rules_included"] == 0
    # Пин правило knowledge содержал, но секция в запрос запуска не попала:
    # доставка обрезана гостевой меткой, а не отсутствием применимых правил.
    assert event["rules_expected"] == 1
    assert event["reason"] == "section_not_in_instructions"
    assert all(marker not in json.dumps(event) for marker in MARKERS)


# -- хранилище и API владельца --------------------------------------------------------


def _space_with_project(tmp_path):
    space = _Space(tmp_path)
    project = space.project_store.create("Grid")
    return space, project.id


def test_delivery_store_whitelists_fields_and_keeps_no_texts(tmp_path):
    space, project_id = _space_with_project(tmp_path)
    # Лишние поля с текстами не проходят whitelist второй линией (стор).
    space.record_project_instruction_delivery(
        _event(project_id=project_id, content=ROOT_ONLY, title=CHILD_OK, rule_id="r-root")
    )
    record_delivery(space, _event(project_id=project_id, run_id="run-2"))
    record_delivery(space, {"project_id": ""})
    record_delivery(space, "garbage")

    db_path = delivery_store.delivery_db_path(space)
    raw = b"".join(
        sibling.read_bytes()
        for sibling in sorted(db_path.parent.glob(db_path.name + "*"))
        if sibling.is_file()
    )
    for marker in MARKERS + ("r-root",):
        assert marker.encode() not in raw
    assert db_path.stat().st_mode & 0o777 == 0o600

    result = read_deliveries(space, project_id)
    assert [d["run_id"] for d in result["deliveries"]] == ["run-2", "run-1"]
    stored = result["deliveries"][0]
    assert stored["included"] is True and stored["revision"] == 7
    assert "content" not in stored and "title" not in stored and "rule_id" not in stored


def test_delivery_store_retention_and_order(tmp_path, monkeypatch):
    space, project_id = _space_with_project(tmp_path)
    monkeypatch.setattr(delivery_store, "KEEP_PER_PROJECT", 3)
    for i in range(5):
        record_delivery(space, _event(project_id=project_id, run_id=f"run-{i}", attempt=i))

    result = read_deliveries(space, project_id, limit=100)
    assert [d["run_id"] for d in result["deliveries"]] == ["run-4", "run-3", "run-2"]
    limited = read_deliveries(space, project_id, limit=1)
    assert [d["run_id"] for d in limited["deliveries"]] == ["run-4"]


def test_deliveries_api_owner_only_and_no_texts(tmp_path):
    space, project_id = _space_with_project(tmp_path)
    record_delivery(space, _event(project_id=project_id, content=ROOT_ONLY))
    client = _client(space)

    resp = client.get(f"/api/projects/{project_id}/instruction-deliveries")
    assert resp.status_code == 200
    body = resp.json()
    assert body["project_id"] == project_id and len(body["deliveries"]) == 1
    assert body["deliveries"][0]["included"] is True
    assert all(marker not in resp.text for marker in MARKERS)

    # Чужой проект в чужом пространстве не виден: 404, как у инструкций.
    foreign_space = _Space(tmp_path / "foreign")
    foreign_space.project_store.create("Other")
    assert _client(foreign_space).get(
        f"/api/projects/{project_id}/instruction-deliveries"
    ).status_code == 404
    assert client.get(
        "/api/projects/prj-unknown0/instruction-deliveries"
    ).status_code == 404
