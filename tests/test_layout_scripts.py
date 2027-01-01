"""Границы служебных скриптов, документации и состава wheel.

Проверяет, что runtime-инструменты отделены от скриптов сопровождения,
прежние точки входа сохранены, catalog поставляется в wheel, а проверка
документации действительно ловит типовые поломки.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import check_docs, wheel_check  # noqa: E402
from scripts import portability_check as script_portability  # noqa: E402
from tools import portability_check as legacy_portability  # noqa: E402


def _run(script: Path, *args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_service_scripts_live_in_scripts_and_are_thin_legacy_wrappers():
    assert (ROOT / "scripts" / "release_check.py").is_file()
    assert (ROOT / "scripts" / "portability_check.py").is_file()
    assert (ROOT / "scripts" / "check_docs.py").is_file()
    assert (ROOT / "scripts" / "wheel_check.py").is_file()

    for name in ("release_check.py", "portability_check.py"):
        wrapper = (ROOT / "tools" / name).read_text(encoding="utf-8")
        assert f"scripts.{name[:-3]}" in wrapper
        assert len(wrapper.splitlines()) < 40

    root_shim = (ROOT / "tools" / "__init__.py").read_text(encoding="utf-8")
    assert "src" in root_shim and "grid" in root_shim
    init_text = (ROOT / "src" / "grid" / "tools" / "__init__.py").read_text(encoding="utf-8")
    assert "scripts/" in init_text
    assert "runtime" in init_text.lower()


def test_old_entry_points_still_run_and_import():
    # Старые пути tools/... остаются рабочими точками входа для документации и тестов.
    for script in (
        ROOT / "tools" / "release_check.py",
        ROOT / "scripts" / "release_check.py",
    ):
        completed = _run(script, "--json")
        report = json.loads(completed.stdout)
        assert completed.returncode == 0, report.get("failed")
        assert report["ok"] is True

    assert legacy_portability.main is script_portability.main
    assert legacy_portability.EXTERNAL == script_portability.EXTERNAL

    completed = _run(ROOT / "tools" / "portability_check.py", "--json", cwd=Path("/tmp"))
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["ok"] is True


def test_catalog_is_included_in_wheel_and_runtime_files_exist():
    with (ROOT / "pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle)
    wheel = project["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert "catalog" in wheel["only-include"]
    assert "src/grid" in wheel["only-include"]
    assert "apps/web_chat" in wheel["only-include"]
    assert "scripts" not in wheel["only-include"]
    # Явное отображение новых путей на прежние имена модулей в wheel.
    sources = wheel["sources"]
    assert sources["src/grid"] == ""
    assert sources["apps/web_chat"] == "web_chat"
    assert sources["apps/node/grid_node"] == "grid_node"

    for name in wheel_check.REQUIRED:
        if name.startswith("catalog/"):
            path = ROOT / name
        else:
            path = ROOT / "src" / "grid" / name
        assert path.is_file() and path.stat().st_size > 0
        if name.startswith("catalog/"):
            assert isinstance(yaml.safe_load(path.read_text(encoding="utf-8")), dict)


def test_wheel_check_requires_catalog_and_forbids_service_scripts(tmp_path):
    good = tmp_path / "good.whl"
    with zipfile.ZipFile(good, "w") as archive:
        for name in wheel_check.REQUIRED:
            archive.writestr(name, "x: 1\n" if name.endswith(".yaml") else "# code\n")
    assert wheel_check.inspect_wheel(good)["ok"] is True

    missing_catalog = tmp_path / "missing.whl"
    with zipfile.ZipFile(missing_catalog, "w") as archive:
        for name in wheel_check.REQUIRED:
            if name != "catalog/models.yaml":
                archive.writestr(name, "x: 1\n")
    result = wheel_check.inspect_wheel(missing_catalog)
    assert result["ok"] is False
    assert "catalog/models.yaml" in " ".join(result["problems"])

    leaking = tmp_path / "leaking.whl"
    with zipfile.ZipFile(leaking, "w") as archive:
        for name in wheel_check.REQUIRED:
            archive.writestr(name, "x: 1\n")
        archive.writestr("scripts/release_check.py", "# operator\n")
    result = wheel_check.inspect_wheel(leaking)
    assert result["ok"] is False
    assert "scripts/release_check.py" in " ".join(result["problems"])


def test_repository_documentation_passes_all_checks():
    report = check_docs.validate(ROOT)
    assert report.ok is True, report.payload(ROOT)["failed"]
    assert report.payload(ROOT)["failed"] == []


def _minimal_docs(root: Path) -> None:
    """Минимальное валидное дерево документации для проверки реакций."""
    for locale in check_docs.LOCALES:
        directory = root / "docs" / locale
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "README.md").write_text(
            "# Title\n\n## Section\n\n[Section](#section)\n", encoding="utf-8"
        )
    demo = root / "examples" / "demo"
    demo.mkdir(parents=True)
    (demo / "config.yaml").write_text("name: demo\n", encoding="utf-8")
    (demo / "README.md").write_text("# Demo\n", encoding="utf-8")


def test_docs_check_detects_locale_link_and_example_faults(tmp_path):
    _minimal_docs(tmp_path)
    assert check_docs.validate(tmp_path).ok is True

    # Паритет локалей: пропал файл в одной локали.
    (tmp_path / "docs" / "ru" / "README.md").unlink()
    assert check_docs.validate(tmp_path).payload(tmp_path)["failed"] == ["docs.locales.parity"]
    (tmp_path / "docs" / "ru" / "README.md").write_text("# Title\n", encoding="utf-8")

    # Битая локальная ссылка и битый якорь.
    readme = tmp_path / "docs" / "en" / "README.md"
    readme.write_text("# Title\n\n[x](missing.md)\n", encoding="utf-8")
    assert "docs.links.local" in check_docs.validate(tmp_path).payload(tmp_path)["failed"]
    readme.write_text("# Title\n\n[x](#missing)\n", encoding="utf-8")
    assert "docs.links.local" in check_docs.validate(tmp_path).payload(tmp_path)["failed"]
    readme.write_text("# Title\n", encoding="utf-8")

    # Недопустимый язык, битый YAML, секрет и ссылка на несуществующий пример.
    readme.write_text(
        "# Title\n\n```nonsense\nok\n```\n\n```yaml\na: [\n```\n\n"
        "`examples/missing`\n\n```bash\nexport KEY=sk-abcdefghijklmnop123456\n```\n",
        encoding="utf-8",
    )
    failed = set(check_docs.validate(tmp_path).payload(tmp_path)["failed"])
    assert {"docs.examples.fences", "docs.examples.references"} <= failed
    readme.write_text("# Title\n", encoding="utf-8")

    # Битый config.yaml примера.
    (tmp_path / "examples" / "demo" / "config.yaml").write_text("name: [\n", encoding="utf-8")
    assert "docs.examples.configs" in check_docs.validate(tmp_path).payload(tmp_path)["failed"]
