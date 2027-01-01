#!/usr/bin/env python3
"""Проверки документации GRID: локали, ссылки и допустимость примеров.

Проверяется без сети и без запуска кода из документации:

* паритет локалей ``docs/en``, ``docs/ru``, ``docs/zh-CN`` — одинаковый набор
  файлов в каждом языке;
* локальные ссылки и якоря во всех markdown-документах репозитория;
* допустимость примеров: разрешённые языки блоков, разбор YAML/JSON,
  компиляция Python, отсутствие секретов, существование упомянутых путей
  ``examples/...`` и корректность YAML-конфигов примеров.

    python scripts/check_docs.py            # сводка, код 1 при ошибке
    python scripts/check_docs.py --json     # один JSON-объект
    python scripts/check_docs.py --root DIR # проверить другую копию дерева
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ("en", "ru", "zh-CN")

#: Языки fenced-блоков, которые документация вправе содержать.
ALLOWED_FENCE_LANGS = frozenset({
    "", "bash", "sh", "shell", "powershell", "pwsh", "python", "py",
    "yaml", "yml", "json", "text", "txt", "toml", "ini", "systemd",
    "nginx", "caddyfile", "dockerfile", "javascript", "js",
})

_SECRET_VALUE_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_FENCE_RE = re.compile(r"^```([^\n]*)\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)
_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HTML_ANCHOR_RE = re.compile(r"""(?:id|name)=["']([^"']+)["']""")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$")


class Report:
    """Результат одного прогона проверок."""

    def __init__(self) -> None:
        self.checks: List[Dict[str, Any]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"check": name, "ok": bool(ok), "detail": detail})
        return ok

    @property
    def ok(self) -> bool:
        return all(item["ok"] for item in self.checks)

    def payload(self, root: Path) -> Dict[str, Any]:
        return {
            "schema": "grid.docs.check",
            "schema_version": 1,
            "root": str(root),
            "ok": self.ok,
            "failed": [item["check"] for item in self.checks if not item["ok"]],
            "checks": self.checks,
        }


def _markdown_files(root: Path) -> List[Path]:
    """Документация, в которой проверяются ссылки и примеры."""
    files: List[Path] = []
    if (root / "README.md").is_file():
        files.append(root / "README.md")
    for base, pattern in (
        ("docs", "*.md"),
        ("examples", "*.md"),
        ("systems", "*.md"),
        ("deploy", "*.md"),
        ("evals", "*.md"),
        ("core", "README.md"),
    ):
        directory = root / base
        if directory.is_dir():
            files.extend(sorted(directory.rglob(pattern)))
    return sorted(dict.fromkeys(files))


def _strip_fences(text: str) -> str:
    return _FENCE_RE.sub(lambda match: "\n" * match.group(0).count("\n"), text)


def _slug(heading: str) -> str:
    text = re.sub(r"<[^>]+>", "", heading)
    text = text.replace("`", "").strip().lower()
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    text = re.sub(r"\s+", "-", text)
    return text


def _anchors(text: str) -> set[str]:
    without_fences = _strip_fences(text)
    found = set(_HTML_ANCHOR_RE.findall(without_fences))
    counts: Dict[str, int] = {}
    for line in without_fences.splitlines():
        match = _HEADING_RE.match(line)
        if not match:
            continue
        base = _slug(match.group(1))
        index = counts.get(base, 0)
        counts[base] = index + 1
        found.add(base if index == 0 else f"{base}-{index}")
    return found


def _link_problems(root: Path) -> List[str]:
    problems: List[str] = []
    anchor_cache: Dict[Path, set[str]] = {}
    for md in _markdown_files(root):
        text = _strip_fences(md.read_text(encoding="utf-8"))
        for match in _LINK_RE.finditer(text):
            raw = match.group(1).strip()
            if raw.startswith("<") and raw.endswith(">"):
                raw = raw[1:-1].strip()
            target = raw.split()[0] if raw else ""
            if not target or target.startswith(
                ("http://", "https://", "mailto:", "tel:", "data:", "javascript:")
            ):
                continue
            path_part, _, anchor = target.partition("#")
            path_part = unquote(path_part)
            if path_part:
                destination = (md.parent / path_part).resolve()
            else:
                destination = md.resolve()
            try:
                relative = md.relative_to(root)
            except ValueError:
                relative = md
            if not destination.exists():
                problems.append(f"{relative}: ссылка ведёт в никуда: {target}")
                continue
            if anchor and destination.is_file() and destination.suffix.lower() == ".md":
                if destination not in anchor_cache:
                    anchor_cache[destination] = _anchors(
                        destination.read_text(encoding="utf-8")
                    )
                if unquote(anchor).lower() not in {
                    value.lower() for value in anchor_cache[destination]
                }:
                    problems.append(f"{relative}: нет якоря #{anchor} в {target}")
    return problems


def _locale_problems(root: Path) -> List[str]:
    problems: List[str] = []
    file_sets: Dict[str, set[str]] = {}
    for locale in LOCALES:
        directory = root / "docs" / locale
        if not directory.is_dir():
            problems.append(f"docs/{locale}: каталог отсутствует")
            continue
        file_sets[locale] = {
            path.relative_to(directory).as_posix()
            for path in directory.rglob("*.md")
        }
    if len(file_sets) != len(LOCALES):
        return problems
    reference = file_sets[LOCALES[0]]
    for locale in LOCALES[1:]:
        for missing in sorted(reference - file_sets[locale]):
            problems.append(f"docs/{locale}: нет файла {missing}")
        for extra in sorted(file_sets[locale] - reference):
            problems.append(f"docs/{locale}: лишний файл {extra}")
    return problems


def _example_config_problems(root: Path) -> List[str]:
    import yaml

    problems: List[str] = []
    examples = root / "examples"
    if not examples.is_dir():
        return problems
    for directory in sorted(path for path in examples.iterdir() if path.is_dir()):
        candidates = [
            directory / name for name in ("config.yaml", "config.yaml.example")
            if (directory / name).is_file()
        ]
        if not candidates:
            problems.append(f"examples/{directory.name}: нет config.yaml или config.yaml.example")
    for path in sorted(examples.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix == ".yaml" or path.name.endswith(".yaml.example"):
            try:
                document = yaml.safe_load(path.read_text(encoding="utf-8"))
            except yaml.YAMLError as exc:
                problems.append(f"{path.relative_to(root)}: невалидный YAML: {str(exc).splitlines()[0]}")
                continue
            if not isinstance(document, dict):
                problems.append(f"{path.relative_to(root)}: ожидался YAML-объект")
    return problems


def _example_reference_problems(root: Path) -> List[str]:
    problems: List[str] = []
    for md in _markdown_files(root):
        try:
            relative = md.relative_to(root)
        except ValueError:
            relative = md
        text = md.read_text(encoding="utf-8")
        for match in _INLINE_CODE_RE.finditer(text):
            token = match.group(1).strip()
            if not token.startswith("examples/"):
                continue
            if any(char in token for char in "<>{}*[]"):
                continue
            candidate = (root / token).resolve()
            if not candidate.exists():
                problems.append(f"{relative}: упомянут несуществующий путь {token}")
    return problems


def _fence_problems(root: Path) -> List[str]:
    import yaml

    problems: List[str] = []
    for md in _markdown_files(root):
        try:
            relative = md.relative_to(root)
        except ValueError:
            relative = md
        text = md.read_text(encoding="utf-8")
        for match in _FENCE_RE.finditer(text):
            first_line = match.group(1).strip().split()
            language = first_line[0].lower() if first_line else ""
            body = match.group(2)
            line = text.count("\n", 0, match.start()) + 1
            where = f"{relative}:{line}"
            if language not in ALLOWED_FENCE_LANGS:
                problems.append(f"{where}: недопустимый язык блока '{language}'")
                continue
            if _SECRET_VALUE_RE.search(body):
                problems.append(f"{where}: пример похож на секрет")
            if language in ("yaml", "yml"):
                try:
                    yaml.safe_load(body)
                except yaml.YAMLError as exc:
                    problems.append(f"{where}: невалидный YAML: {str(exc).splitlines()[0]}")
            elif language == "json":
                try:
                    json.loads(body)
                except ValueError as exc:
                    problems.append(f"{where}: невалидный JSON: {exc}")
            elif language in ("python", "py"):
                try:
                    compile(body, str(relative), "exec")
                except SyntaxError as exc:
                    problems.append(f"{where}: не компилируется Python: {exc}")
        if _SECRET_VALUE_RE.search(text):
            problems.append(f"{relative}: документ содержит строку, похожую на секрет")
    return problems


def validate(root: Path) -> Report:
    root = root.resolve()
    report = Report()

    problems = _locale_problems(root)
    report.check("docs.locales.parity", not problems, "; ".join(problems) or "ok")

    problems = _link_problems(root)
    report.check("docs.links.local", not problems, "; ".join(problems) or "ok")

    problems = _fence_problems(root)
    report.check("docs.examples.fences", not problems, "; ".join(problems) or "ok")

    problems = _example_reference_problems(root)
    report.check("docs.examples.references", not problems, "; ".join(problems) or "ok")

    problems = _example_config_problems(root)
    report.check("docs.examples.configs", not problems, "; ".join(problems) or "ok")

    return report


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(ROOT), help="корень проверяемого дерева")
    parser.add_argument("--json", action="store_true", help="вывести JSON")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    report = validate(root)
    if args.json:
        print(json.dumps(report.payload(root), ensure_ascii=False, indent=2))
    else:
        print(f"Документация GRID ({root})")
        for item in report.checks:
            mark = "OK" if item["ok"] else "FAIL"
            print(f"  [{mark}] {item['check']}: {item['detail']}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
