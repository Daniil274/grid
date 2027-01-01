#!/usr/bin/env python3
"""Проверить состав собранного wheel: ресурсы catalog на месте, служебных скриптов нет.

    python scripts/wheel_check.py dist/grid_agent_system-*.whl
    python scripts/wheel_check.py --json dist/*.whl

Код 0 — все переданные wheel прошли проверку, 1 — есть замечания.
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List

#: Файлы, без которых установленный из wheel рантайм не найдёт каталог.
REQUIRED = (
    "catalog/providers.yaml",
    "catalog/models.yaml",
    "catalog/model_profiles.yaml",
    "core/__init__.py",
)

#: То, что не должно попадать в поставку: служебные проверки и обёртки под tools/.
FORBIDDEN = (
    "scripts/",
    "tools/release_check.py",
    "tools/portability_check.py",
)


def inspect_wheel(path: Path) -> Dict[str, Any]:
    names = set()
    empty: List[str] = []
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            names.add(info.filename)
            if info.filename in REQUIRED and info.file_size == 0:
                empty.append(info.filename)
    missing = [name for name in REQUIRED if name not in names]
    forbidden = sorted(
        name for name in names
        if any(name == item or name.startswith(item) for item in FORBIDDEN)
    )
    problems = []
    if missing:
        problems.append("нет обязательных файлов: " + ", ".join(missing))
    if empty:
        problems.append("пустые обязательные файлы: " + ", ".join(empty))
    if forbidden:
        problems.append("в wheel попали служебные скрипты: " + ", ".join(forbidden))
    return {
        "wheel": str(path),
        "ok": not problems,
        "problems": problems,
        "catalog": sorted(name for name in names if name.startswith("catalog/")),
    }


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("wheels", nargs="+", help="пути к .whl")
    parser.add_argument("--json", action="store_true", help="вывести JSON")
    args = parser.parse_args(argv)

    results = []
    for raw in args.wheels:
        path = Path(raw)
        if not path.is_file():
            results.append({"wheel": str(path), "ok": False,
                            "problems": ["файл не найден"], "catalog": []})
            continue
        try:
            results.append(inspect_wheel(path))
        except (OSError, zipfile.BadZipFile) as exc:
            results.append({"wheel": str(path), "ok": False,
                            "problems": [str(exc)], "catalog": []})

    ok = all(item["ok"] for item in results)
    if args.json:
        print(json.dumps({"ok": ok, "wheels": results}, ensure_ascii=False, indent=2))
    else:
        for item in results:
            mark = "OK" if item["ok"] else "FAIL"
            print(f"[{mark}] {item['wheel']}: catalog={len(item['catalog'])}")
            for problem in item["problems"]:
                print(f"  - {problem}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
