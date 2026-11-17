"""Migration and inspection from the shell.

    python -m core.tracker import-bd OLD.json --into DIR
    python -m core.tracker verify OLD.json --into DIR
    python -m core.tracker export --into DIR

``import-bd`` takes the file ``bd export --json > OLD.json`` writes.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import store
from .export import export_jsonl, import_bd, verify
from .issues import Tracker


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m core.tracker")
    sub = parser.add_subparsers(dest="command", required=True)

    importer = sub.add_parser("import-bd", help="load a bd export into the native tracker")
    importer.add_argument("export_file")
    importer.add_argument("--into", default=".", help="project directory")

    checker = sub.add_parser("verify", help="compare a bd export with the native tracker")
    checker.add_argument("export_file")
    checker.add_argument("--into", default=".", help="project directory")

    exporter = sub.add_parser("export", help="write the JSONL mirror")
    exporter.add_argument("--into", default=".", help="project directory")

    args = parser.parse_args(argv)
    directory = Path(args.into).resolve()

    if args.command == "import-bd":
        stats = import_bd(args.export_file, directory)
        print(json.dumps(stats, ensure_ascii=False, indent=1))
        report = verify(args.export_file, directory)
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0 if report["ok"] else 1

    if args.command == "verify":
        report = verify(args.export_file, directory)
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0 if report["ok"] else 1

    tracker = Tracker(directory)
    try:
        written = export_jsonl(tracker, store.export_path(directory))
    finally:
        tracker.disconnect()
    print(f"exported {written} tasks to {store.export_path(directory)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
