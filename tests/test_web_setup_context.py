"""Веб-слой: контекст подготовки хода, привязка setup-событий и ревизия.

Проверяем реальный путь web_chat.session:
- предпроверка ревизии судит тот же эффективный конфиг хода, что уходит в
  фабрику (strict-manual Exact вне models.use), поэтому повторный ход с
  неизменной конфигурацией не шлёт ложное уведомление и не меняет pin;
- настоящая смена конфигурации по-прежнему видна и перепинивает разговор;
- web передаёт agent_key/context_id и личность исполнителя до запуска
  auto_run, а setup-строки и предупреждения привязаны к своим событиям.
"""

from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

import pytest
import yaml

from core import revisions
from core.config import Config
from core.context import ContextManager
from core.tool_check import ToolIssue
from web_chat import model_preference as mp
from web_chat import systems as systems_module
from web_chat.observer import WebStreamObserver
from web_chat.session import ChatSession
from web_chat.space import UserSpace
from web_chat.systems import SystemRegistry
from web_chat.trace import TraceRecorder
from web_chat.turns import TurnBoard


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GRID_CONFIG_DIR", str(home / ".grid" / "config"))
    for name in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "GRID_MODELS_FILE"):
        monkeypatch.delenv(name, raising=False)


def _config(tmp_path, **settings) -> Config:
    (tmp_path / "work").mkdir(exist_ok=True)
    document = {
        "settings": {
            "default_agent": "coordinator",
            "max_turns": 5,
            "agent_timeout": 30,
            "working_directory": str(tmp_path / "work"),
            "logs_directory": str(tmp_path / "logs"),
            "mcp_enabled": False,
            "agent_logging": {"enabled": False},
            **settings,
        },
        "providers": {
            "p": {"name": "p", "base_url": "https://llm.test/v1", "api_key": "test-key"}
        },
        "models": {
            "m": {"name": "m", "provider": "p", "context_window": 100000},
        },
        "prompt_templates": {"base": "You are a careful assistant."},
        "agents": {
            "coordinator": {
                "name": "Coordinator",
                "model": "m",
                "tools": [],
                "base_prompt": "base",
            },
        },
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return Config(str(path))


class _Socket:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, event: dict) -> None:
        self.sent.append(event)


class _Space:
    """Минимальное пространство веб-чата поверх настоящего Config/ContextManager."""

    def __init__(self, manager: ContextManager, config: Config, *, issues=()):
        self._manager = manager
        self.config = config
        self.issues = list(issues)
        self.turns = TurnBoard()
        self.user_id = "test"
        self.seen: list[dict] = []
        self.resolutions: list[SimpleNamespace] = []
        self.registry = SimpleNamespace(
            default_key=lambda: "coordinator",
            selection_is_valid=lambda system, agent: True,
            agent_label=lambda system, agent: "Coordinator",
            config=lambda key: config,
            agent_issues=lambda system, agent: list(self.issues),
        )

    def context_manager(self):
        return self._manager

    def registry_of(self, context_id):
        return self.registry

    def agent_label(self, system, agent):
        return "Coordinator"

    def workspace_label_of(self, context_id):
        return "."

    def model_chain_catalog(self, system_key, agent_key, context_id=None):
        return {"m": {"name": "m", "provider": "p"}}

    def exact_model_catalog(self, context_id=None):
        return {
            "m": {"name": "m", "provider": "p", "context_window": 100000},
            "extra": {"name": "extra", "provider": "p", "context_window": 4096},
        }

    async def resolve_turn(self, message, *, system_key=None, agent_key=None, context_id=None):
        config = self.config
        resolution = SimpleNamespace(
            system="coordinator",
            agent="coordinator",
            config=config,
            factory=None,
            routed_system=False,
            routed_agent=False,
            routed=True,
            warning="",
        )

        async def run_agent(**kwargs):
            # Так же, как ядро: admit_turn пинит разговор по эффективному
            # конфигу фабрики (после возможного Exact-расширения).
            self.seen.append(
                {
                    **kwargs,
                    "effective_config": resolution.config,
                    "observer": kwargs.get("stream_observer"),
                }
            )
            revisions.admit_turn(self._manager, kwargs["context_id"], resolution.config)
            return "ok"

        async def continue_agent(*args, **kwargs):
            return await run_agent(**kwargs)

        factory = SimpleNamespace(
            run_agent=run_agent,
            continue_agent=continue_agent,
            request_stop=lambda context_id: False,
            models=SimpleNamespace(config=config, access=None),
        )
        resolution.factory = factory
        self.resolutions.append(resolution)
        return resolution

    async def warm_agent(self, agent_key, system_key=None, *, context_id=None):
        return None

    def admit_turn(self, turn=None):
        return None

    def update_conversation_metadata(self, *args, **kwargs):
        return None


async def _run_turn(session: ChatSession, text: str, prefs: mp.ModelPreferences):
    started = await session._start(
        text, "coordinator", "coordinator", model_preferences=prefs
    )
    assert started is True
    running = session._turns.running(session.context_id)
    assert running is not None
    turn, task = running
    with contextlib.suppress(Exception):
        await task
    return turn


async def test_exact_manual_repin_notice_is_not_repeated_when_config_is_unchanged(tmp_path):
    """Предпроверка и ядро судят один эффективный конфиг: без ложного repin."""
    config = _config(tmp_path)
    manager = ContextManager(persist_path=str(tmp_path / "logs" / "context.json"))
    manager.ensure_context("ctx")
    revisions.admit_turn(manager, "ctx", config)  # разговор запинен на базовом конфиге
    base_digest = manager.revision_manifest("ctx")["system"]["digest"]

    space = _Space(manager, config)
    manual = mp.ModelPreferences.from_dict(
        {"targets": {"coordinator": {"coordinator": {"mode": "manual", "model_key": "extra"}}}}
    )

    # Первый ход с Exact вне models.use: ревизия видит расширенную копию и
    # честно сообщает о смене, ядро пинит ту же копию.
    socket = _Socket()
    session = ChatSession(space, socket, "ctx")
    await _run_turn(session, "first", manual)
    notices = [e for e in socket.sent if e["type"] == "revision_notice"]
    assert [n["code"] for n in notices] == [revisions.SYSTEM_CONFIG_CHANGED]
    effective = space.seen[-1]["effective_config"]
    assert revisions.environment_of(effective)["system"]["digest"] != base_digest
    pinned = manager.revision_manifest("ctx")
    assert pinned["system"]["digest"] == revisions.environment_of(effective)["system"]["digest"]
    assert len(manager.revision_history("ctx")) == 1

    # Повторный ход с неизменной конфигурацией: уведомления нет, pin не меняется.
    socket2 = _Socket()
    session2 = ChatSession(space, socket2, "ctx")
    await _run_turn(session2, "second", manual)
    assert not [e for e in socket2.sent if e["type"] == "revision_notice"]
    assert manager.revision_manifest("ctx") == pinned
    assert len(manager.revision_history("ctx")) == 1

    # Настоящая смена конфигурации не скрыта: уведомление и новый pin.
    config.config.settings.max_turns = 6
    socket3 = _Socket()
    session3 = ChatSession(space, socket3, "ctx")
    await _run_turn(session3, "third", manual)
    notices3 = [e for e in socket3.sent if e["type"] == "revision_notice"]
    assert [n["code"] for n in notices3] == [revisions.SYSTEM_CONFIG_CHANGED]
    assert manager.revision_manifest("ctx") != pinned
    assert len(manager.revision_history("ctx")) == 2


async def test_web_turn_passes_agent_context_before_run_and_binds_warnings(tmp_path):
    """Веб передаёт agent_key/context_id и личность исполнителя до auto_run."""
    config = _config(tmp_path)
    manager = ContextManager(persist_path=str(tmp_path / "logs" / "context.json"))
    manager.ensure_context("ctx")

    issue = ToolIssue(
        kind="missing_tool", problem="unavailable", tool="beads_init", hint="install it"
    )
    space = _Space(manager, config, issues=[issue])
    socket = _Socket()
    session = ChatSession(space, socket, "ctx")
    turn = await _run_turn(session, "hello", mp.default_preferences())

    call = space.seen[-1]
    assert call["agent_key"] == "coordinator"
    assert call["context_id"] == "ctx"
    assert call["user_id"] == "test"
    observer = call["observer"]
    # Личность исполнителя выставлена до run_agent (и до auto_run внутри него).
    assert observer.author_key == "coordinator/coordinator"
    assert observer.agent_label == "Coordinator"

    # Предупреждение о проблемах инструментов привязано к ходу и агенту.
    warnings = [e for e in socket.sent if e["type"] == "tool_issues"]
    assert len(warnings) == 1
    assert warnings[0]["system"] == "coordinator"
    assert warnings[0]["agent"] == "coordinator"
    assert warnings[0]["run_id"] == turn.run_id
    trace = observer._recorder.snapshot()
    # Предупреждение лежит в trace хода как warn-строка.
    assert any(row.get("tone") == "warn" for row in trace)


def test_setup_policy_event_binds_to_its_own_row_by_call_id():
    """Setup-строка и вердикт policy связываются по call_id, не по имени."""
    recorder = TraceRecorder(lambda _: None)
    observer = WebStreamObserver(recorder, emit_token=lambda _: None)
    observer.tool_call_started(
        "coordinator", "beads_init", {"id": "bd-1"}, call_id="auto:1", startup=True
    )
    # Параллельная модель зовёт тот же инструмент под другим id.
    observer.tool_call_started("coordinator", "beads_init", {"id": "bd-2"}, call_id="model:2")
    observer.handle_policy_event(
        {
            "rule": "policy_check",
            "decision": "deny",
            "tool": "beads_init",
            "call_id": "auto:1",
            "source": "filter",
            "reasons": ["blocked"],
        }
    )
    observer.tool_call_finished(
        "coordinator",
        "beads_init",
        json.dumps({"status": "blocked", "rule": "policy_filter"}),
        call_id="auto:1",
    )
    observer.tool_call_finished("coordinator", "beads_init", "ok", call_id="model:2")

    rows = {row["id"]: row for row in recorder.snapshot()}
    setup = next(row for row in rows.values() if row.get("startup"))
    other = next(row for row in rows.values() if not row.get("startup"))
    assert setup["status"] == "error"
    assert setup["policy"]["decision"] == "deny"
    assert other["status"] == "done"
    assert not other.get("policy")
    assert observer.policy_blocks == 1


def test_profile_change_invalidates_cached_tool_issues_without_disabling_cache(
    tmp_path, monkeypatch
):
    """После смены профиля диагностика свежая сразу, а между сменами кэш работает."""
    config = _config(tmp_path)
    state = {"connected": False, "calls": 0}

    def fake_diagnose(cfg, **kwargs):
        state["calls"] += 1
        if not state["connected"]:
            return [
                ToolIssue(
                    kind="missing_credentials",
                    problem="no key",
                    tool="model",
                    hint="add a key",
                )
            ]
        return []

    monkeypatch.setattr(systems_module, "diagnose", fake_diagnose)
    registry = SystemRegistry(
        base_config=config,
        build_factory=lambda cfg: SimpleNamespace(config=cfg),
    )

    first = registry.issues(registry.default_key())
    assert [issue.kind for issue in first] == ["missing_credentials"]
    assert state["calls"] == 1
    # В пределах TTL неизменная диагностика берётся из кэша.
    assert registry.issues(registry.default_key()) == first
    assert state["calls"] == 1

    class Space:
        def _built_factories(self):
            return []

        def _attach_model_profiles(self, cfg) -> None:
            return None

        def _inherit_memory(self, cfg, system_key) -> None:
            return None

        def _registries(self):
            return [registry]

        sync_model_profiles = UserSpace.sync_model_profiles
        _invalidate_registry_issues = UserSpace._invalidate_registry_issues

    space = Space()
    space.config = config
    state["connected"] = True
    space.sync_model_profiles()

    # Сразу после смены профиля предупреждение не устаревает на TTL.
    assert registry.issues(registry.default_key()) == []
    assert state["calls"] == 2
    # Кэш по-прежнему включён: повторное чтение не запускает диагностику.
    assert registry.issues(registry.default_key()) == []
    assert state["calls"] == 2
