"""Диагностика моделей с профилями: type-only агент и agent-tool.

Проверка должна видеть ту же цепочку моделей, что и сборка агента
(Config.get_agent → ModelProfiles.resolve_agent), и различать пустую
цепочку, неизвестную модель, отсутствие доступа и отсутствие ключа.
"""

from __future__ import annotations

import pytest
import yaml

from core.config import Config
from core.model_profiles import ModelProfiles
from core.tool_check import CONFIG, ENVIRONMENT, diagnose

MISSING_ENV = "GRID_TEST_MISSING_KEY"


def _write_config(tmp_path, *, agents, tools, providers, models):
    document = {
        "settings": {"default_agent": next(iter(agents))},
        "providers": providers,
        "models": models,
        "tools": tools,
        "agents": agents,
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    return path


def _provider(api_key=None):
    spec = {"name": "p", "base_url": "http://localhost"}
    if api_key:
        spec["api_key"] = api_key
    else:
        spec["api_key_env"] = MISSING_ENV
    return spec


def _agents(model="m"):
    return {
        "worker": {"name": "worker", "description": "worker agent", "type": "strong", "tools": []},
        "lead": {"name": "lead", "description": "lead agent", "model": model, "tools": ["ask_worker"]},
    }


def _tools():
    return {"ask_worker": {"type": "agent", "description": "call worker", "target_agent": "worker"}}


def _profiles(tmp_path, base, strong_chain):
    service = ModelProfiles(
        personal_path=tmp_path / "personal.json",
        admin_path=tmp_path / "admin.json",
        is_admin=True,
        user_id="u1",
        server_providers=lambda: dict(base.config.providers),
        server_models=lambda: dict(base.config.models),
    )
    if strong_chain is not None:
        service.update(
            {
                "types": {"strong": "Strong"},
                "profiles": {
                    "custom": {
                        "name": "Custom",
                        "providers": [],
                        "types": {"strong": list(strong_chain)},
                    }
                },
            }
        )
    return service


class _StubProfiles:
    """Резолвер, подставляющий модель, которой нет в конфиге."""

    def expand_document(self, raw, base_dir=None):
        return dict(raw)

    def resolve_agent(self, agent_key, agent, grid):
        if agent_key == "worker":
            return agent.model_copy(update={"model": ["ghost"]})
        return agent

    def resolve_tool(self, tool_key, tool, grid):
        return tool


class _Credentials:
    def __init__(self, ready=False, reason=""):
        self.ready = ready
        self.reason = reason

    def available(self, provider):
        return self.ready

    def problem(self, provider):
        return self.reason


@pytest.fixture(autouse=True)
def _no_test_key(monkeypatch):
    monkeypatch.delenv(MISSING_ENV, raising=False)


def test_type_only_agent_and_agent_tool_use_resolved_profile_chain(tmp_path):
    path = _write_config(
        tmp_path,
        agents=_agents(),
        tools=_tools(),
        providers={"p": _provider("k")},
        models={"m": {"name": "m", "provider": "p"}},
    )
    base = Config(str(path), str(tmp_path))
    service = _profiles(tmp_path, base, ["m"])
    config = Config(str(path), str(tmp_path), model_profiles=service)

    assert config.get_agent("worker").model_keys() == ["m"]
    assert diagnose(config) == []


def test_type_only_agent_without_assigned_chain_is_empty_not_missing_key(tmp_path):
    path = _write_config(
        tmp_path,
        agents=_agents(),
        tools=_tools(),
        providers={"p": _provider("k")},
        models={"m": {"name": "m", "provider": "p"}},
    )
    base = Config(str(path), str(tmp_path))
    service = _profiles(tmp_path, base, None)
    config = Config(str(path), str(tmp_path), model_profiles=service)

    issues = diagnose(config)
    worker = [issue for issue in issues if issue.agent == "worker" and issue.tool is None]
    tool = [issue for issue in issues if issue.tool == "ask_worker"]
    assert len(worker) == 1 and worker[0].kind == CONFIG
    assert "model chain is empty" in worker[0].problem
    assert len(tool) == 1 and tool[0].kind == CONFIG
    assert "model chain is empty" in tool[0].problem
    for issue in worker + tool:
        assert "API key" not in issue.problem
        assert ".env" not in issue.hint


def test_profile_empty_chain_is_reported_as_empty(tmp_path):
    path = _write_config(
        tmp_path,
        agents=_agents(),
        tools=_tools(),
        providers={"p": _provider("k")},
        models={"m": {"name": "m", "provider": "p"}},
    )
    base = Config(str(path), str(tmp_path))
    service = _profiles(tmp_path, base, [])
    config = Config(str(path), str(tmp_path), model_profiles=service)

    issues = diagnose(config)
    assert any(issue.agent == "worker" and "model chain is empty" in issue.problem for issue in issues)
    assert any(issue.tool == "ask_worker" and "model chain is empty" in issue.problem for issue in issues)


def test_fallback_chain_reports_primary_only_not_none_of_models(tmp_path):
    path = _write_config(
        tmp_path,
        agents=_agents(model="m2"),
        tools=_tools(),
        providers={"p1": _provider(), "p2": _provider("k")},
        models={
            "m1": {"name": "m1", "provider": "p1"},
            "m2": {"name": "m2", "provider": "p2"},
        },
    )
    base = Config(str(path), str(tmp_path))
    service = _profiles(tmp_path, base, ["m1", "m2"])
    config = Config(str(path), str(tmp_path), model_profiles=service)

    issues = diagnose(config)
    worker = [issue for issue in issues if issue.agent == "worker" and issue.tool is None]
    tool = [issue for issue in issues if issue.tool == "ask_worker"]
    assert len(worker) == 1 and worker[0].kind == ENVIRONMENT
    assert "primary model unusable" in worker[0].problem
    assert "fallback models will answer" in worker[0].problem
    assert len(tool) == 1 and tool[0].kind == ENVIRONMENT
    assert "primary model unusable" in tool[0].problem
    assert "fallback models will answer" in tool[0].problem
    for issue in worker + tool:
        assert "none of its models" not in issue.problem


def test_unknown_resolved_model_is_a_config_problem_not_a_key(tmp_path):
    path = _write_config(
        tmp_path,
        agents=_agents(),
        tools=_tools(),
        providers={"p": _provider("k")},
        models={"m": {"name": "m", "provider": "p"}},
    )
    config = Config(str(path), str(tmp_path), model_profiles=_StubProfiles())

    issues = diagnose(config)
    worker = [issue for issue in issues if issue.agent == "worker" and issue.tool is None]
    tool = [issue for issue in issues if issue.tool == "ask_worker"]
    assert len(worker) == 1 and worker[0].kind == CONFIG
    assert "model 'ghost' is not declared" in worker[0].problem
    assert len(tool) == 1 and tool[0].kind == CONFIG
    assert "model 'ghost' is not declared" in tool[0].problem
    for issue in worker + tool:
        assert "API key" not in issue.problem


def test_account_credentials_do_not_advise_env_for_agent_or_agent_tool(tmp_path):
    path = _write_config(
        tmp_path,
        agents=_agents(),
        tools=_tools(),
        providers={"p": _provider()},
        models={"m": {"name": "m", "provider": "p"}},
    )
    base = Config(str(path), str(tmp_path))
    service = _profiles(tmp_path, base, ["m"])
    config = Config(str(path), str(tmp_path), model_profiles=service)
    reason = "No credential for provider 'p' on your plan. Add your own key in the settings, or ask an admin."

    issues = diagnose(config, credentials=_Credentials(False, reason))
    worker = [issue for issue in issues if issue.agent == "worker" and issue.tool is None]
    tool = [issue for issue in issues if issue.tool == "ask_worker"]
    assert len(worker) == 1 and worker[0].kind == ENVIRONMENT
    assert reason in worker[0].problem
    assert len(tool) == 1 and tool[0].kind == ENVIRONMENT
    assert reason in tool[0].problem
    for issue in worker + tool:
        assert "none of its models has an API key" not in issue.problem
        assert "Add your own key in the settings" in issue.hint
        assert ".env" not in issue.hint
