"""The index from a command line: build it, then ask it questions.

    python -m core.codeindex build [--path DIR] [--force]
    python -m core.codeindex status [--path DIR]
    python -m core.codeindex search NAME | node NAME | callers NAME | impact NAME
    python -m core.codeindex context "how does routing work" | files PREFIX

Read-only questions on a project without an index build one first: a question
is not a reason to fail, only a reason to pay for a build once.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, List, Optional

from .indexer import build as build_index
from . import query, store


def _open(project: Path, *, need: bool) -> Optional[Any]:
    if need and not store.is_indexed(project):
        build_index(project)
    if not store.index_path(project).is_file():
        return None
    return store.open_for(project)


def _print(value: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, indent=2, ensure_ascii=False))
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (list, tuple)):
                print(f"{key}: {len(item)}")
                for entry in item:
                    if isinstance(entry, dict):
                        where = f"{entry.get('path', '')}:{entry.get('line', '')}"
                        name = entry.get("qualname") or entry.get("name") or entry.get("path", "")
                        note = " (approximate)" if entry.get("approximate") else ""
                        print(f"  {name}  {where}{note}")
                    else:
                        print(f"  {entry}")
            elif isinstance(item, dict):
                print(f"{key}:")
                for inner_key, inner in item.items():
                    print(f"  {inner_key}: {inner}")
            else:
                print(f"{key}: {item}")
        return
    if isinstance(value, list):
        for entry in value:
            if isinstance(entry, dict):
                where = f"{entry.get('path', '')}:{entry.get('line', '')}"
                print(f"{entry.get('qualname') or entry.get('name') or entry.get('path')}  {where}")
            else:
                print(entry)
        return
    print(value)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m core.codeindex", description=__doc__)
    # Shared with every subcommand: "build --path ." reads better than "--path . build".
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--path", default=argparse.SUPPRESS,
                        help="project to index (default: current directory)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="machine-readable output")
    parser.add_argument("--path", default=".", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_parser = subparsers.add_parser("build", parents=[common], help="build or update the index")
    build_parser.add_argument("--force", action="store_true", help="re-read every file")
    subparsers.add_parser("sync", parents=[common], help="same as build")
    subparsers.add_parser("status", parents=[common], help="what the index holds")
    for name in ("search", "node", "callers", "callees", "impact", "context"):
        sub = subparsers.add_parser(name, parents=[common])
        sub.add_argument("name" if name != "context" else "query")
        if name == "impact":
            sub.add_argument("--depth", type=int, default=2)
        if name in ("search", "callers", "callees"):
            sub.add_argument("--limit", type=int, default=20)
    files_parser = subparsers.add_parser("files", parents=[common])
    files_parser.add_argument("prefix", nargs="?", default="")

    args = parser.parse_args(argv)
    project = Path(args.path).resolve()
    project.mkdir(parents=True, exist_ok=True)

    if args.command in ("build", "sync"):
        report = build_index(project, force=getattr(args, "force", False))
        if args.json:
            _print({key: value for key, value in report.__dict__.items()}, as_json=True)
        else:
            print(report.text())
            for error in report.errors[:10]:
                print(f"  unreadable: {error}")
            if len(report.errors) > 10:
                print(f"  ... and {len(report.errors) - 10} more")
        return 1 if report.errors and not report.parsed and not report.unchanged else 0

    connection = _open(project, need=args.command != "status")
    if connection is None:
        print(f"no index at {store.index_path(project)}: run build first", file=sys.stderr)
        return 2
    try:
        if args.command == "status":
            value: Any = query.status(connection)
        elif args.command == "search":
            value = query.search(connection, args.name, limit=args.limit)
        elif args.command == "node":
            value = query.node(connection, args.name, root=project) or {}
        elif args.command == "callers":
            value = query.callers(connection, args.name, limit=args.limit)
        elif args.command == "callees":
            value = query.callees(connection, args.name, limit=args.limit)
        elif args.command == "impact":
            value = query.impact(connection, args.name, depth=args.depth)
        elif args.command == "context":
            value = query.context(connection, args.query)
        elif args.command == "files":
            value = query.files(connection, args.prefix)
        else:  # pragma: no cover - argparse keeps this unreachable
            parser.error(f"unknown command {args.command}")
            return 2
    finally:
        connection.close()
    _print(value, as_json=args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
