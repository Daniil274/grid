"""Физическая миграция библиотеки в src/grid и приложений в apps.

Проверяет, что реализации лежат на новых местах, корневые имена остаются
тонкими шимами совместимости, а пути сборки и Docker указывают на новые
каталоги без копий и симлинков.
"""

from __future__ import annotations

import importlib
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

LIBRARY_PACKAGES = ("core", "tools", "utils", "schemas")
APP_PACKAGES = ("web_chat", "grid_control", "timeline", "context_inspector", "grid_node")
CLI_MODULES = ("agent_chat.py", "grid.py", "grid_mcp.py")


def test_physical_layout_has_library_and_apps():
    for name in LIBRARY_PACKAGES:
        real = ROOT / "src" / "grid" / name
        assert (real / "__init__.py").is_file(), name
    assert (ROOT / "src" / "grid" / "core" / "paths.py").is_file()

    assert (ROOT / "apps" / "web_chat" / "server.py").is_file()
    for name in ("agent_chat.py", "grid.py", "grid_mcp.py"):
        assert (ROOT / "apps" / "cli" / name).is_file(), name
    for name in ("grid_control", "timeline", "context_inspector"):
        assert (ROOT / "apps" / "cli" / name / "__init__.py").is_file(), name
    assert (ROOT / "apps" / "node" / "grid_node" / "__init__.py").is_file()
    assert (ROOT / "apps" / "node" / "grid_node_go" / "go.mod").is_file()


def test_root_shims_are_thin_and_redirect_to_real_packages():
    for name in LIBRARY_PACKAGES + APP_PACKAGES:
        shim = ROOT / name / "__init__.py"
        assert shim.is_file(), f"нет шима {name}"
        # В старом каталоге не должно оставаться копий реализации.
        # В tools/ допустимы только тонкие обёртки служебных скриптов.
        allowed = {"release_check.py", "portability_check.py"} if name == "tools" else set()
        siblings = [
            p for p in (ROOT / name).iterdir()
            if p.name != "__init__.py" and p.suffix == ".py" and p.name not in allowed
        ]
        assert siblings == [], f"копии реализации в корне {name}: {siblings}"
        text = shim.read_text(encoding="utf-8")
        assert "src/grid" in text or "apps" in text, name
        assert len(text.splitlines()) < 80, f"шим {name} слишком толстый"

    for name in CLI_MODULES:
        shim = ROOT / name
        assert shim.is_file()
        text = shim.read_text(encoding="utf-8")
        assert "apps" in text and "cli" in text
        assert len(text.splitlines()) < 80, f"шим {name} слишком толстый"


def test_legacy_imports_resolve_to_canonical_modules():
    expected = {
        "core.paths": "src/grid/core/paths.py",
        "tools.runtime.bash_tool": "src/grid/tools/runtime/bash_tool.py",
        "web_chat.server": "apps/web_chat/server.py",
        "grid_control": "apps/cli/grid_control/__init__.py",
        "timeline": "apps/cli/timeline/__init__.py",
        "context_inspector": "apps/cli/context_inspector/__init__.py",
        "grid_node": "apps/node/grid_node/__init__.py",
    }
    for name, relative in expected.items():
        module = importlib.import_module(name)
        path = Path(module.__file__).resolve()
        assert path == (ROOT / relative).resolve(), f"{name} -> {path}"

    for name in CLI_MODULES:
        module = importlib.import_module(name[:-3])
        assert Path(module.__file__).resolve() == (ROOT / "apps" / "cli" / name).resolve()


def test_no_symlinks_in_migrated_sources():
    links = []
    for base in (ROOT / "src", ROOT / "apps"):
        for directory, dirnames, filenames in os.walk(base):
            for entry in dirnames + filenames:
                candidate = Path(directory) / entry
                if candidate.is_symlink():
                    links.append(str(candidate.relative_to(ROOT)))
    assert links == []


def test_tools_directory_resolves_for_checkout_and_wheel_like_layout(tmp_path):
    from core.paths import resolve_tools_directory

    config = tmp_path / "project" / "config"
    project = tmp_path / "project" / "src" / "grid"
    project.mkdir(parents=True)
    (project / "tools" / "runtime").mkdir(parents=True)
    (tmp_path / "project" / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    config.mkdir(parents=True)
    assert resolve_tools_directory(config, "../../tools/runtime") == (project / "tools" / "runtime").resolve()

    direct = tmp_path / "explicit" / "tools"
    direct.mkdir(parents=True)
    assert resolve_tools_directory(config, str(direct)) == direct.resolve()


def test_docker_and_go_build_point_to_new_paths():
    dockerfile = (ROOT / "docker" / "browser-machine" / "Dockerfile").read_text(encoding="utf-8")
    ignore = (ROOT / "docker" / "browser-machine" / "Dockerfile.dockerignore").read_text(encoding="utf-8")
    build = (ROOT / "apps" / "node" / "grid_node_go" / "build.sh").read_text(encoding="utf-8")

    assert "COPY apps/node/grid_node /opt/grid_node/grid_node" in dockerfile
    assert "!apps/node/grid_node/" in ignore
    assert "../../dist/grid-node" in build
    assert "./apps/node/grid_node_go/build.sh" in build
