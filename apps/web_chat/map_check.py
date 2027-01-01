"""Diagnose the map's tracker read the way the server performs it.

    python -m web_chat.map_check <project-dir> [--project-id ID] [--json]

The command runs the *server's own* functions - ``_project_space``,
``_own_tracker`` and ``_tasks`` - through a stand-in space whose only project
is the directory named. It therefore cannot drift from what
``GET /api/projects/{id}/map`` would do: it *is* that path, with the answer
printed.

The tracker is read in this process from the project's own database file, so
the read cannot change the project: it opens one SQLite file read-only in
spirit and writes nothing. The exit code is 0 only when the tracker was read
and its tasks belong to the project.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

#: Enough of web_chat.space for the map's read: one project, named here.
_SPACE = ("project", "chat_spaces", "workspace_path", "projects_dir", "slug")


def _stand_in(directory: Path, project_id: str) -> SimpleNamespace:
    """A space whose single project is *directory*, shaped as the map expects."""
    return SimpleNamespace(
        chat_spaces=True,
        workspace_path=str(directory),
        projects_dir=str(directory),
        slug="map-check",
        projects=[{"id": project_id, "name": project_id, "path": str(directory)}],
        project=lambda pid: {"id": pid, "name": pid, "path": str(directory)} if pid == project_id else None,
    )


def _report(directory: Path, project_id: str, slice_: Any) -> Dict[str, Any]:
    payload = getattr(slice_, "payload", None) or getattr(slice_, "tasks", None)
    if not isinstance(payload, dict):
        payload = {}
    items = payload.get("items") or []
    return {
        "directory": str(directory),
        "project_id": project_id,
        "database": str(Path(directory) / ".grid" / "tracker" / "tracker.sqlite3"),
        "available": bool(payload.get("available")),
        "reason_code": payload.get("reason_code"),
        "reason": payload.get("reason"),
        "tasks": len(items),
        "ids": [item.get("id") for item in items],
        "foreign_ids": [item.get("id") for item in items
                        if not str(item.get("id") or "").startswith(project_id + "-")],
    }


def _emit_text(report: Dict[str, Any]) -> None:
    print(f"project:   {report['project_id']}")
    print(f"directory: {report['directory']}")
    print(f"database:  {report['database']}")
    if not report["available"]:
        print(f"tracker:   not read ({report['reason_code']}): {report['reason']}")
        return
    print(f"tracker:   read, {report['tasks']} task(s)")
    for task_id in report["ids"]:
        print(f"  {task_id}")
    if report["foreign_ids"]:
        print(f"foreign:   {', '.join(report['foreign_ids'])}")


def main(argv: Optional[List[str]] = None) -> int:
    from web_chat import map_api

    parser = argparse.ArgumentParser(prog="python -m web_chat.map_check")
    parser.add_argument("directory", help="the project's directory")
    parser.add_argument("--project-id", default=None, help="the project's id (default: its name)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)

    directory = Path(args.directory).expanduser().resolve()
    if not directory.is_dir():
        print(f"not a directory: {directory}", file=sys.stderr)
        return 2
    project_id = args.project_id or directory.name

    slice_ = asyncio.run(map_api._tasks(_stand_in(directory, project_id), project_id))
    report = _report(directory, project_id, slice_)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _emit_text(report)
    if not report["available"] or report["foreign_ids"]:
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - the command's own entry point
    raise SystemExit(main())
