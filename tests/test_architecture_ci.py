"""Архитектурные проверки CI: границы, фронтенд-импорты, дефолты и wheel.

Позитивные и негативные сценарии фиксируют, что ``scripts/check_architecture.py``,
``scripts/check_config.py`` и ``scripts/wheel_check.py`` реально вызываются в
workflow и действительно ловят нарушения, а не только возвращают 0.
"""

from __future__ import annotations

import json
import textwrap
import zipfile
from pathlib import Path

import yaml

from scripts import check_architecture, wheel_check

ROOT = Path(__file__).resolve().parents[1]


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content), encoding="utf-8")


def _by_name(checks):
    return {item["check"]: item for item in checks}


def _minimal_defaults(root: Path) -> None:
    """Временный checkout с согласованными дефолтами и зеркалом."""
    _write(root / "routing.yaml", """
        providers_file: catalog/providers.yaml
        routing:
          systems: {}
    """)
    _write(root / "deploy" / "routing.yaml", """
        providers_file: ../catalog/providers.yaml
        routing:
          systems: {}
    """)
    _write(root / "catalog" / "providers.yaml", """
        version: 1
        providers: {}
    """)
    _write(root / "catalog" / "models.yaml", """
        models: {}
    """)
    _write(root / ".env.example", "EXAMPLE_KEY=value\n")

    from core.config import sources

    sources.sync_mirror(root)


def test_repository_passes_architecture_checks():
    checks = _by_name(check_architecture.validate(ROOT))
    assert set(checks) == {
        "architecture.boundaries",
        "architecture.frontend_imports",
        "architecture.defaults",
    }
    failed = {name: item["detail"] for name, item in checks.items() if not item["ok"]}
    assert failed == {}, failed
    assert checks["architecture.boundaries"]["scanned"] > 0


def test_boundaries_allow_layering_and_reject_cross_area_imports(tmp_path):
    _write(tmp_path / "src/grid/core/ok.py", """
        import utils.helper
        from schemas import schema
        import tools.function_tools
        import grid_node.tunnel
    """)
    _write(tmp_path / "src/grid/utils/helper.py", "import schemas\n")
    _write(tmp_path / "apps/web_chat/app.py", "import core\nfrom grid_node import tunnel\n")
    _write(tmp_path / "apps/cli/grid.py", "import core\nimport web_chat\n")
    _write(tmp_path / "apps/node/grid_node/tunnel.py", "import grid_node\n")
    _write(tmp_path / "examples/demo/main.py", "import core\nimport tools\n")
    _write(tmp_path / "scripts/check.py", "import core\n")

    result = check_architecture.check_boundaries(tmp_path)
    assert result["ok"] is True, result["problems"]

    # Необязательный тестовый хук внутри try/except ImportError допустим.
    _write(tmp_path / "src/grid/tools/function_tools.py", """
        try:
            from tests.mock_tools import MOCK_TOOLS
        except ImportError:
            pass
    """)
    assert check_architecture.check_boundaries(tmp_path)["ok"] is True

    cases = [
        ("src/grid/core/bad.py", "import web_chat.server\n", "web_chat"),
        ("src/grid/core/bad.py", "from examples.demo import main\n", "examples"),
        ("src/grid/utils/bad.py", "import web_chat\n", "web_chat"),
        ("apps/web_chat/bad.py", "import scripts.check\n", "scripts"),
        ("apps/web_chat/bad.py", "import examples.demo\n", "examples"),
        ("examples/demo/bad.py", "import scripts.check\n", "scripts"),
        ("src/grid/tools/bad.py", "import tests.test_tools\n", "tests"),
    ]
    for relative, source, target in cases:
        victim = tmp_path / relative
        saved = victim.read_text(encoding="utf-8") if victim.is_file() else None
        _write(victim, source)
        result = check_architecture.check_boundaries(tmp_path)
        assert result["ok"] is False, f"{relative}: {source} должно ловиться"
        assert target in " ".join(result["problems"])
        if saved is None:
            victim.unlink()
        else:
            victim.write_text(saved, encoding="utf-8")


def test_frontend_imports_check_resolution_escape_and_static_urls(tmp_path):
    web = tmp_path / "apps" / "web_chat"
    _write(web / "js" / "main.js", """
        import { x } from "./lib/a.js";
        const lazy = () => import("./lib/a.js");
        const css = "/static/styles/base.css";
    """)
    _write(web / "js" / "lib" / "a.js", "export const x = 1;\n")
    _write(web / "styles" / "base.css", "body {}\n")
    _write(web / "index.html", '<script src="/static/js/main.js"></script>\n')

    result = check_architecture.check_frontend_imports(tmp_path)
    assert result["ok"] is True, result["problems"]

    # Битая относительная ссылка и динамический импорт.
    _write(web / "js" / "lib" / "a.js", "")
    main = web / "js" / "main.js"
    main.write_text('import { y } from "./lib/missing.js";\n', encoding="utf-8")
    result = check_architecture.check_frontend_imports(tmp_path)
    assert result["ok"] is False
    assert "missing.js" in " ".join(result["problems"])

    # Импорт за пределы приложения.
    main.write_text('import "../../core/x.js";\n', encoding="utf-8")
    result = check_architecture.check_frontend_imports(tmp_path)
    assert result["ok"] is False
    assert "выходит за пределы web_chat" in " ".join(result["problems"])

    # Битая статическая ссылка в JS и HTML.
    main.write_text('const x = "/static/styles/missing.css";\n', encoding="utf-8")
    result = check_architecture.check_frontend_imports(tmp_path)
    assert result["ok"] is False
    assert "missing.css" in " ".join(result["problems"])
    main.write_text("", encoding="utf-8")
    (web / "index.html").write_text(
        '<script src="/static/js/missing.js"></script>\n', encoding="utf-8"
    )
    result = check_architecture.check_frontend_imports(tmp_path)
    assert result["ok"] is False
    assert "missing.js" in " ".join(result["problems"])


def test_defaults_check_detects_mirror_and_deploy_drift(tmp_path):
    _minimal_defaults(tmp_path)
    result = check_architecture.check_defaults(tmp_path)
    assert result["ok"] is True, result["problems"]

    # Дрейф производного deploy/routing.yaml.
    (tmp_path / "deploy" / "routing.yaml").write_text(
        "providers_file: catalog/providers.yaml\nrouting:\n  systems: {}\n",
        encoding="utf-8",
    )
    result = check_architecture.check_defaults(tmp_path)
    assert result["ok"] is False
    assert "deploy.routing" in " ".join(result["problems"])

    # Дрейф зеркала .grid/config относительно канонического файла.
    (tmp_path / "routing.yaml").write_text(
        "providers_file: catalog/other.yaml\nrouting:\n  systems: {}\n",
        encoding="utf-8",
    )
    result = check_architecture.check_defaults(tmp_path)
    assert result["ok"] is False
    assert "mirror.canonical" in " ".join(result["problems"])


def test_architecture_cli_reports_json_and_exit_codes(tmp_path, capsys):
    _minimal_defaults(tmp_path)
    _write(tmp_path / "apps/web_chat/js/main.js", "export const ok = 1;\n")

    code = check_architecture.main(["--json", "--root", str(tmp_path)])
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["ok"] is True
    assert report["failed"] == []

    _write(tmp_path / "src/grid/core/bad.py", "import web_chat\n")
    code = check_architecture.main(["--json", "--root", str(tmp_path)])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["ok"] is False
    assert "architecture.boundaries" in report["failed"]


def _make_wheel(path: Path, names) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(
                name,
                "x: 1\n" if name.endswith(".yaml") else "# содержимое\n",
            )
    return path


def test_wheel_check_requires_library_and_apps_and_forbids_old_layout(tmp_path, capsys):
    full_names = list(wheel_check.REQUIRED) + list(wheel_check.APP_REQUIRED)
    good = _make_wheel(tmp_path / "good.whl", full_names)
    assert wheel_check.inspect_wheel(good, full=True)["ok"] is True
    assert wheel_check.main(["--json", str(good)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # CLI требует приложения полного wheel.
    missing_app = _make_wheel(
        tmp_path / "missing-app.whl",
        [name for name in full_names if name != "web_chat/__main__.py"],
    )
    result = wheel_check.inspect_wheel(missing_app, full=True)
    assert result["ok"] is False
    assert "web_chat/__main__.py" in " ".join(result["problems"])
    assert wheel_check.main([str(missing_app)]) == 1
    capsys.readouterr()

    # Нет библиотечного пакета — ловится и в базовом режиме.
    missing_lib = _make_wheel(
        tmp_path / "missing-lib.whl",
        [name for name in wheel_check.REQUIRED if name != "tools/__init__.py"]
        + list(wheel_check.APP_REQUIRED),
    )
    result = wheel_check.inspect_wheel(missing_lib, full=True)
    assert result["ok"] is False
    assert "tools/__init__.py" in " ".join(result["problems"])

    # Старая раскладка checkout и служебные каталоги не должны попадать в wheel.
    leaking = _make_wheel(
        tmp_path / "leaking-layout.whl",
        full_names + ["src/grid/core/__init__.py", "apps/web_chat/__main__.py"],
    )
    result = wheel_check.inspect_wheel(leaking, full=True)
    assert result["ok"] is False
    joined = " ".join(result["problems"])
    assert "src/grid/core/__init__.py" in joined
    assert "apps/web_chat/__main__.py" in joined


def test_workflows_call_architecture_defaults_wheel_and_new_paths():
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    cd = yaml.safe_load((ROOT / ".github" / "workflows" / "cd.yml").read_text(encoding="utf-8"))

    def runs(job):
        return "\n".join(
            str(step.get("run", "")) for step in ci["jobs"][job]["steps"]
        )

    assert "scripts/check_architecture.py" in runs("architecture")
    assert "scripts/check_config.py" in runs("architecture")
    assert "scripts/wheel_check.py" in runs("wheel")
    assert "import core, web_chat, grid_node" in runs("wheel")
    # JS-тесты включают tests/frontend_layout.test.mjs через маску.
    assert "tests/*.test.mjs" in runs("js")

    ci_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    cd_text = (ROOT / ".github" / "workflows" / "cd.yml").read_text(encoding="utf-8")
    assert "tools/release_check.py" not in ci_text
    assert "tools/portability_check.py" not in ci_text
    assert "tools/release_check.py" not in cd_text
    assert "scripts/wheel_check.py dist/*.whl" in cd_text
    package_runs = "\n".join(
        str(step.get("run", "")) for step in cd["jobs"]["package"]["steps"]
    )
    assert "PYTHONPATH=src/grid" in package_runs
    assert "core.__version__" in package_runs
