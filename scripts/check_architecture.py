#!/usr/bin/env python3
"""Проверки архитектурных границ, фронтенд-импортов и единых дефолтов.

Проверяет:
* импорты между областями ``core``/``tools``/``utils``/``schemas``,
  приложениями ``web_chat``/``cli``/``node``, ``examples`` и ``scripts``:
  зависеть можно только от разрешённых областей (см. ``ALLOWED``);
* относительные и динамические импорты фронтенда ``apps/web_chat``, а также
  статические URL ``/static/...`` из HTML и JS: всё должно существовать и не
  выходить за пределы каталога приложения;
* единый источник дефолтов и отсутствие дрейфа производных файлов
  (``core.config.sources.check`` — то же, что делает ``scripts/check_config.py``).

    python scripts/check_architecture.py          # итог и exit 1 при нарушении
    python scripts/check_architecture.py --json   # один JSON-объект
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

#: Каталоги областей относительно корня checkout.
AREAS: Dict[str, str] = {
    "core": "src/grid/core",
    "tools": "src/grid/tools",
    "utils": "src/grid/utils",
    "schemas": "src/grid/schemas",
    "web_chat": "apps/web_chat",
    "cli": "apps/cli",
    "node": "apps/node/grid_node",
    "examples": "examples",
    "scripts": "scripts",
}

#: Верхнеуровневые имена модулей -> область, которой они принадлежат.
#: Пакеты приложений в wheel и checkout импортируются под прежними именами.
MODULE_AREA: Dict[str, str] = {
    "core": "core",
    "tools": "tools",
    "utils": "utils",
    "schemas": "schemas",
    "web_chat": "web_chat",
    "agent_chat": "cli",
    "grid": "cli",
    "grid_mcp": "cli",
    "grid_control": "cli",
    "timeline": "cli",
    "context_inspector": "cli",
    "grid_node": "node",
    "examples": "examples",
    "scripts": "scripts",
    "tests": "tests",
    "apps": "apps",
    "src": "src",
}

#: Разрешённые внутренние зависимости: что область может импортировать.
#: Правило одностороннее: core/utils/schemas не знают о web_chat, CLI и
#: примерах; tools исторически использует ленивые хуки web_chat
#: (ui/project/lazy-инструменты); grid_node — общий протокол узла, его могут
#: импортировать core/tools/web_chat; приложения не импортируют примеров и
#: служебных скриптов; примеры — листья, их не импортирует никто.
ALLOWED: Dict[str, Set[str]] = {
    "core": {"core", "tools", "utils", "schemas", "node"},
    "tools": {"core", "tools", "utils", "schemas", "web_chat", "node"},
    "utils": {"core", "utils", "schemas"},
    "schemas": {"schemas"},
    "web_chat": {"web_chat", "core", "tools", "utils", "schemas", "node"},
    "cli": {"cli", "core", "tools", "utils", "schemas", "web_chat"},
    "node": {"node"},
    "examples": {"examples", "core", "tools", "utils", "schemas", "web_chat"},
    "scripts": {"scripts", "core", "tools", "utils", "schemas", "web_chat"},
}


def _iter_python_files(base: Path) -> Iterable[Path]:
    if not base.is_dir():
        return []
    return sorted(
        path for path in base.rglob("*.py")
        if "__pycache__" not in path.parts
    )


def _catches_import_error(node: ast.Try) -> bool:
    for handler in node.handlers:
        if handler.type is None:
            return True
        names = []
        if isinstance(handler.type, ast.Name):
            names = [handler.type.id]
        elif isinstance(handler.type, ast.Tuple):
            names = [item.id for item in handler.type.elts if isinstance(item, ast.Name)]
        if any(name in {"ImportError", "ModuleNotFoundError", "Exception"} for name in names):
            return True
    return False


def _imported_modules(tree: ast.AST) -> List[Tuple[int, str]]:
    """Верхнеуровневые имена импортов файла: [(строка, имя), ...].

    Импорты внутри ``try ... except ImportError`` считаются необязательными
    (например, тестовый мок) и границу не нарушают.
    """
    found: List[Tuple[int, str]] = []
    guarded: Set[int] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and _catches_import_error(node):
            for child in node.body:
                for inner in ast.walk(child):
                    guarded.add(id(inner))

    for node in ast.walk(tree):
        if id(node) in guarded:
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((getattr(node, "lineno", 0), alias.name.split(".")[0]))
        elif isinstance(node, ast.ImportFrom):
            # Относительные импорты остаются внутри своей области.
            if node.level or not node.module:
                continue
            found.append((getattr(node, "lineno", 0), node.module.split(".")[0]))
    return found


def check_boundaries(root: Path = ROOT) -> Dict[str, Any]:
    """Границы импортов между областями."""
    base = Path(root)
    problems: List[str] = []
    scanned = 0
    for area, relative in AREAS.items():
        allowed = ALLOWED[area]
        for path in _iter_python_files(base / relative):
            scanned += 1
            rel = path.relative_to(base).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except (OSError, SyntaxError) as exc:
                problems.append(f"{rel}: не разобран: {exc}")
                continue
            for line, top in _imported_modules(tree):
                target = MODULE_AREA.get(top)
                if target is None:
                    continue
                if target not in allowed:
                    problems.append(
                        f"{rel}:{line}: область {area} не может импортировать "
                        f"{top} (область {target})"
                    )
    return {
        "check": "architecture.boundaries",
        "ok": not problems,
        "scanned": scanned,
        "detail": "; ".join(problems) if problems else f"{scanned} файлов в границах",
        "problems": problems,
    }


#: Поставляемые библиотеки не проверяем на импорты и дубли (как frontend_layout).
_VENDORED = {
    "js/lib/highlight.lib.js",
    "js/lib/highlight.extra.js",
    "js/lib/mermaid.lib.js",
    "js/lib/katex/katex.min.js",
}

_BLOCK_COMMENT = re.compile(r"/\*[\s\S]*?\*/")
_LINE_COMMENT = re.compile(r"(^|[^:\\])//[^\n]*")
_IMPORT_PATTERNS = (
    re.compile(r"""(?:^|[;\n])\s*(?:import|export)\s+(?:[^;"']*?\s+from\s+)?["']([^"']+)["']"""),
    re.compile(r"""\bimport\s*\(\s*["']([^"']+)["']\s*\)"""),
)
_STATIC_URL = re.compile(r"""["'](/static/[^"']+)["']""")


def _strip_comments(source: str) -> str:
    source = _BLOCK_COMMENT.sub("", source)
    return _LINE_COMMENT.sub(lambda match: match.group(1), source)


def _import_specifiers(source: str) -> List[str]:
    clean = _strip_comments(source)
    specs: List[str] = []
    for pattern in _IMPORT_PATTERNS:
        specs.extend(match.group(1) for match in pattern.finditer(clean))
    return specs


def _inside(path: Path, base: Path) -> bool:
    try:
        path.resolve().relative_to(base.resolve())
    except ValueError:
        return False
    return True


def _resolve_frontend(file: Path, spec: str, web_root: Path) -> Tuple[str, Path | None]:
    """Вернуть ('outside' | 'missing' | 'ok', путь) для спецификатора импорта."""
    clean = spec.split("?")[0].split("#")[0]
    if clean.startswith("."):
        target = (file.parent / clean)
    elif clean.startswith("/static/"):
        target = web_root / clean[len("/static/"):]
    else:
        return "skip", None
    if not _inside(target, web_root):
        return "outside", target
    for candidate in (target, Path(str(target) + ".js"), Path(str(target) + ".css")):
        if candidate.is_file():
            return "ok", candidate
    return "missing", target


def check_frontend_imports(root: Path = ROOT) -> Dict[str, Any]:
    """Импорты и статические URL фронтенда внутри apps/web_chat."""
    base = Path(root)
    web_root = base / "apps" / "web_chat"
    problems: List[str] = []
    if not web_root.is_dir():
        return {
            "check": "architecture.frontend_imports",
            "ok": False,
            "detail": "нет каталога apps/web_chat",
            "problems": ["нет каталога apps/web_chat"],
        }
    js_files = sorted(
        path for path in web_root.rglob("*.js")
        if "__pycache__" not in path.parts
        and path.relative_to(web_root).as_posix() not in _VENDORED
    )
    for path in js_files:
        rel = path.relative_to(base).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:
            problems.append(f"{rel}: не прочитан: {exc}")
            continue
        for spec in _import_specifiers(source):
            status, target = _resolve_frontend(path, spec, web_root)
            if status == "outside":
                problems.append(f"{rel}: импорт выходит за пределы web_chat: {spec}")
            elif status == "missing":
                problems.append(f"{rel}: не найден импорт {spec} ({target})")
        for match in _STATIC_URL.finditer(_strip_comments(source)):
            url = match.group(1).split("?")[0].split("#")[0]
            target = web_root / url[len("/static/"):]
            if not _inside(target, web_root):
                problems.append(f"{rel}: URL выходит за пределы web_chat: {url}")
            elif not target.is_file():
                problems.append(f"{rel}: битый статический URL {url}")

    for html in sorted(web_root.glob("*.html")):
        rel = html.relative_to(base).as_posix()
        try:
            source = html.read_text(encoding="utf-8")
        except OSError as exc:
            problems.append(f"{rel}: не прочитан: {exc}")
            continue
        for match in re.finditer(r'(?:src|href)="(/static/[^"]+)"', source):
            url = match.group(1).split("?")[0].split("#")[0]
            target = web_root / url[len("/static/"):]
            if not _inside(target, web_root):
                problems.append(f"{rel}: URL выходит за пределы web_chat: {url}")
            elif not target.is_file():
                problems.append(f"{rel}: битый статический URL {url}")
    return {
        "check": "architecture.frontend_imports",
        "ok": not problems,
        "scanned": len(js_files),
        "detail": "; ".join(problems) if problems else f"{len(js_files)} JS-файлов в порядке",
        "problems": problems,
    }


def check_defaults(root: Path = ROOT) -> Dict[str, Any]:
    """Единый источник дефолтов и отсутствие дрейфа производных файлов."""
    try:
        from core.config import sources
    except Exception as exc:  # pragma: no cover - зависит от окружения
        return {
            "check": "architecture.defaults",
            "ok": False,
            "detail": f"не удалось импортировать core.config.sources: {exc}",
            "problems": [f"не удалось импортировать core.config.sources: {exc}"],
        }
    checks = sources.check(Path(root))
    failed = [item for item in checks if not item["ok"]]
    problems = [f"{item['check']}: {item['detail']}" for item in failed]
    return {
        "check": "architecture.defaults",
        "ok": not failed,
        "detail": "; ".join(problems) if problems else f"{len(checks)} проверок дефолтов ok",
        "problems": problems,
    }


def validate(root: Path = ROOT) -> List[Dict[str, Any]]:
    """Все архитектурные проверки для checkout в *root*."""
    return [
        check_boundaries(root),
        check_frontend_imports(root),
        check_defaults(root),
    ]


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="вывести JSON-отчёт")
    parser.add_argument("--root", default=str(ROOT), help="корень checkout")
    args = parser.parse_args(argv)

    checks = validate(Path(args.root))
    failed = [item for item in checks if not item["ok"]]
    if args.json:
        print(json.dumps({
            "schema": "grid.architecture.check",
            "schema_version": 1,
            "ok": not failed,
            "failed": [item["check"] for item in failed],
            "checks": checks,
        }, ensure_ascii=False, indent=2))
    else:
        for item in checks:
            mark = "ok  " if item["ok"] else "FAIL"
            print(f"{mark} {item['check']}: {item['detail']}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
