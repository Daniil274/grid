#!/usr/bin/env python3
"""Проверка единого источника дефолтов и дрейфа производных конфигов.

Проверяет:
* зеркало ``.grid/config`` совпадает с каноническими файлами checkout;
* ``deploy/routing.yaml`` выводится из ``routing.yaml`` (без host-only систем,
  с путями относительно ``deploy/``);
* ``.env.example`` объявляет все ключи провайдеров из ``catalog/providers.yaml``.

    python scripts/check_config.py              # итог и exit 1 при дрейфе
    python scripts/check_config.py --json       # один JSON-объект
    python scripts/check_config.py --sync       # пересобрать .grid/config
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import sources  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Проверка источников дефолтов Grid")
    parser.add_argument("--json", action="store_true", help="вывести JSON-отчёт")
    parser.add_argument("--sync", action="store_true", help="пересобрать зеркало .grid/config")
    args = parser.parse_args(argv)

    if args.sync:
        changed = sources.sync_mirror(ROOT)
        if args.json:
            print(json.dumps({
                "schema": "grid.config.sync",
                "schema_version": 1,
                "updated": [str(path.relative_to(ROOT)) for path in changed],
            }, ensure_ascii=False))
        else:
            if changed:
                for path in changed:
                    print(f"обновлён  {path.relative_to(ROOT)}")
            else:
                print("Зеркало .grid/config уже совпадает с каноническими файлами.")
        return 0

    checks = sources.check(ROOT)
    failed = [item for item in checks if not item["ok"]]
    if args.json:
        print(json.dumps({
            "schema": "grid.config.check",
            "schema_version": 1,
            "ok": not failed,
            "failed": [item["check"] for item in failed],
            "checks": checks,
        }, ensure_ascii=False))
    else:
        for item in checks:
            status = "ok  " if item["ok"] else "FAIL"
            print(f"{status} {item['check']}: {item['detail']}")
    return 0 if not failed else 1


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
