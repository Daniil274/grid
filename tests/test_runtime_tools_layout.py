"""Проверки раскладки рабочих инструментов после выноса из examples.

Тест фиксирует:
1) реализации runtime-инструментов лежат в tools/runtime, а веб-поиск/загрузка
   страниц — в core/integrations;
2) конфиги примеров, использующие эти инструменты, направлены на новый путь;
3) старые пути examples/coder/tools оставлены тонкими шимами совместимости,
   отдающими те же объекты инструментов;
4) инструменты можно импортировать и вызвать без каталога examples.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "src" / "grid" / "tools" / "runtime"
INTEGRATIONS = ROOT / "src" / "grid" / "core" / "integrations"
OLD_TOOLS = ROOT / "examples" / "coder" / "tools"

RUNTIME_MODULES = {
    "bash_tool": "bash_tool",
    "file_tools": "file_read",
    "search_tools": "glob_tool",
    "notebook_tool": "notebook_read",
    "todo_tool": "todo_write",
    "workspace_tools": "workspace_overview",
}
WEB_TOOLS = {"web_fetch", "web_search"}
ALL_TOOLS = {
    "bash_tool",
    "file_read",
    "file_write",
    "file_edit",
    "file_append",
    "glob_tool",
    "grep_tool",
    "web_fetch",
    "web_search",
    "notebook_read",
    "notebook_edit",
    "notebook_create",
    "todo_write",
    "todo_list",
    "todo_delete",
    "todo_clear",
    "workspace_overview",
}


def _load_shim(name: str, path: Path):
    """Загрузить файл старого пути так же, как его грузит тест или загрузчик."""
    module_name = f"old_coder_tools_{name}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
        return module
    finally:
        sys.modules.pop(module_name, None)


def test_runtime_implementations_live_outside_examples():
    for module in RUNTIME_MODULES:
        assert (RUNTIME / f"{module}.py").is_file(), f"нет {module}.py в tools/runtime"
    assert (INTEGRATIONS / "web_tools.py").is_file(), "веб-инструменты не лежат в core/integrations"
    assert (RUNTIME / "web_tools.py").is_file(), "нет фасада для загрузчика проектных инструментов"


def test_examples_tools_are_thin_compatibility_shims():
    for module in (*RUNTIME_MODULES, "web_tools"):
        path = OLD_TOOLS / f"{module}.py"
        assert path.is_file(), f"нет шима совместимости {path.relative_to(ROOT)}"
        text = path.read_text(encoding="utf-8")
        assert len(text) < 2000, f"{path.relative_to(ROOT)} всё ещё содержит реализацию"
        target = "core.integrations.web_tools" if module == "web_tools" else f"tools.runtime.{module}"
        assert target in text


def test_example_configs_point_to_runtime_tools():
    from core.paths import resolve_tools_directory

    configs = [
        ROOT / "examples" / "coder" / "config.yaml",
        ROOT / "examples" / "coordinator-pipeline" / "config.yaml",
        ROOT / "examples" / "voice-assistant" / "config.yaml.example",
    ]
    for path in configs:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        directory = document["settings"]["project_tools"]["tools_directory"]
        assert "examples/coder/tools" not in directory
        resolved = resolve_tools_directory(path.parent, directory)
        assert resolved == RUNTIME.resolve(), f"{path.relative_to(ROOT)}: {directory} -> {resolved}"


def test_platform_tools_load_and_run_without_examples():
    from core.managers.project_tools_loader import ProjectToolsLoader

    loader = ProjectToolsLoader(str(ROOT / "examples" / "coder"), "../../tools/runtime")
    loaded = loader.load_project_tools()
    assert ALL_TOOLS <= set(loaded), f"не загружены: {sorted(ALL_TOOLS - set(loaded))}"
    assert loader.load_errors == {}
    for name in ("file_read", "glob_tool", "web_search"):
        assert loader.get_tool(name) is not None


def test_compatibility_imports_expose_the_same_tools():
    from core.integrations import web_tools as canonical_web
    from tools.runtime import bash_tool as canonical_bash
    from tools.runtime import file_tools as canonical_files
    from tools.runtime import search_tools as canonical_search

    assert _load_shim("bash_tool", OLD_TOOLS / "bash_tool.py").bash_tool is canonical_bash.bash_tool
    assert _load_shim("file_tools", OLD_TOOLS / "file_tools.py").file_read is canonical_files.file_read
    assert _load_shim("search_tools", OLD_TOOLS / "search_tools.py").grep_tool is canonical_search.grep_tool
    assert _load_shim("web_tools", OLD_TOOLS / "web_tools.py").web_fetch is canonical_web.web_fetch


def test_canonical_file_and_search_tools_can_be_called(agent_workspace):
    from tools.runtime import file_tools, search_tools

    async def invoke(tool, **arguments):
        return await tool.on_invoke_tool(None, json.dumps(arguments))

    written = asyncio.run(invoke(file_tools.file_write, filepath="notes/a.txt", content="needle\n"))
    assert "created" in written.lower()
    read = asyncio.run(invoke(file_tools.file_read, filepath="notes/a.txt"))
    assert "needle" in read
    found = asyncio.run(invoke(search_tools.glob_tool, pattern="**/*.txt", directory="notes"))
    assert "a.txt" in found


def test_web_tools_are_available_from_integrations_and_loader_facade():
    from core.integrations import web_tools
    from tools.runtime import web_tools as facade

    assert web_tools.web_search is facade.web_search
    assert web_tools.web_fetch is facade.web_fetch
    assert "render_js" not in web_tools.web_fetch.params_json_schema["properties"]


def test_platform_tool_packages_do_not_depend_on_examples():
    package = ROOT / "src" / "grid" / "core" / "tool_packages"
    for path in sorted(package.rglob("*.py")):
        assert "examples/coder/tools" not in path.read_text(encoding="utf-8")
