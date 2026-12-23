"""Привязка вызовов beads к трекеру проекта и безопасность device-workdir."""

import json
from types import SimpleNamespace

import pytest

from agents.tool_context import ToolContext

from core.tracker import store
from tools import beads_tools


def _context(factory):
    """Контекст инструмента с заданной фабрикой (как у координатора/init_tools)."""
    return ToolContext(
        context=SimpleNamespace(factory=factory, container_id=None, run_id="run-test"),
        tool_name="beads",
        tool_call_id="c1",
        tool_arguments="{}",
    )


def _native(directory):
    """Создать нативный трекер в каталоге проекта."""
    store.open_for(directory).close()


def _factory(shared, workspace, target="cloud", workdir="", extras=None, bound=True):
    return SimpleNamespace(
        tracker_directory=str(shared) if bound else None,
        container_id=None,
        config=SimpleNamespace(get_working_directory=lambda: str(workspace)),
        extra_roots=extras or {},
        execution_target_of=lambda: (target, workdir),
    )


@pytest.mark.asyncio
async def test_two_beads_without_directory_use_the_bound_tracker(tmp_path, monkeypatch):
    """Два разных bead_id без directory читаются из привязанного трекера, а не из нового."""
    from utils.path_utils import factory_path_context

    shared = tmp_path / "project"
    workspace = tmp_path / "chat"
    shared.mkdir()
    workspace.mkdir()
    _native(shared)
    factory = _factory(shared, workspace)
    monkeypatch.chdir(workspace)

    bound = _context(factory)
    first = json.loads(await beads_tools.beads_create.on_invoke_tool(
        bound, json.dumps({"title": "Первый", "description": "one"})
    ))
    second = json.loads(await beads_tools.beads_create.on_invoke_tool(
        bound, json.dumps({"title": "Второй", "description": "two"})
    ))
    assert first["id"] != second["id"]

    # Контекст без фабрики (temp-контекст init_tools) наследует её из текущего
    # окружения и обязан видеть тот же привязанный трекер.
    with factory_path_context(factory):
        one = json.loads(await beads_tools.beads_show.on_invoke_tool(
            _context(None), json.dumps({"bead_id": first["id"]})
        ))[0]
        two = json.loads(await beads_tools.beads_show.on_invoke_tool(
            _context(None), json.dumps({"bead_id": second["id"]})
        ))[0]
    assert one["id"] == first["id"] and one["title"] == "Первый"
    assert two["id"] == second["id"] and two["title"] == "Второй"
    assert not (workspace / ".grid" / "tracker").exists()
    assert (shared / ".grid" / "tracker").exists()


@pytest.mark.asyncio
async def test_device_workdir_and_subdir_resolve_to_the_bound_tracker(tmp_path, monkeypatch):
    """Абсолютный workdir устройства — корень проекта, а не <server-workspace>/home/..."""
    from utils import path_utils

    shared = tmp_path / "project"
    workspace = tmp_path / "chat"
    shared.mkdir()
    workspace.mkdir()
    _native(shared)
    device_root = "/srv/agent-work/project"
    factory = _factory(
        shared, workspace, target="device:dev-7", workdir=device_root,
        extras={"/project": str(shared)},
    )
    context = _context(factory)
    monkeypatch.chdir(workspace)
    created = json.loads(await beads_tools.beads_create.on_invoke_tool(
        context, json.dumps({"title": "На устройстве", "description": "work"})
    ))

    shown = json.loads(await beads_tools.beads_show.on_invoke_tool(
        context, json.dumps({"bead_id": created["id"], "directory": device_root})
    ))[0]
    nested = json.loads(await beads_tools.beads_show.on_invoke_tool(
        context, json.dumps({"bead_id": created["id"], "directory": device_root + "/src"})
    ))[0]
    assert shown["id"] == created["id"]
    assert nested["id"] == created["id"]

    # Явный серверный путь проекта по-прежнему законно ведёт к тому же трекеру.
    by_project = json.loads(await beads_tools.beads_show.on_invoke_tool(
        context, json.dumps({"bead_id": created["id"], "directory": "/project"})
    ))[0]
    assert by_project["id"] == created["id"]

    # Посторонний каталог внутри server workspace не появился и трекер там не создан.
    assert not (workspace / device_root.lstrip("/")).exists()
    assert not (workspace / ".grid" / "tracker").exists()

    # Абсолютный путь устройства вне workdir — явная ошибка, а не серверный путь.
    outside = await beads_tools.beads_show.on_invoke_tool(
        context, json.dumps({"bead_id": created["id"], "directory": device_root + "-other"})
    )
    assert ("tracker_scope" in outside) or ("is on device:dev-7" in outside)
    assert str(workspace) not in outside
    assert not (workspace / (device_root + "-other").lstrip("/")).exists()

    # Явные серверные пути и относительные пути разрешаются как раньше.
    assert path_utils.resolve_agent_path(str(workspace), factory) == str(workspace.resolve())
    assert path_utils.resolve_agent_path("/project", factory) == str(shared.resolve())
    assert path_utils.resolve_agent_path("src", factory) == str((workspace / "src").resolve())
    with pytest.raises(ValueError):
        path_utils.resolve_agent_path(device_root, factory)
    assert path_utils.display_agent_path(device_root + "/src", factory) == "."


@pytest.mark.asyncio
async def test_without_bound_tracker_device_workdir_is_refused_without_creating_one(tmp_path, monkeypatch):
    """Без привязанного трекера device-workdir не превращается в новый трекер на сервере."""
    workspace = tmp_path / "chat"
    workspace.mkdir()
    device_root = "/srv/agent-work/unknown"
    factory = _factory(
        tmp_path / "unused", workspace, target="device:dev-9",
        workdir=device_root, bound=False,
    )
    context = _context(factory)
    monkeypatch.chdir(workspace)
    result = await beads_tools.beads_init.on_invoke_tool(
        context, json.dumps({"directory": device_root + "/sub"})
    )
    assert ("is on device:dev-9" in result) or ("tracker_scope" in result)
    assert not (workspace / device_root.lstrip("/")).exists()
    assert not (workspace / ".grid" / "tracker").exists()
