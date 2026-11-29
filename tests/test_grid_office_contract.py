"""End-to-end stitching of the map payload to the scene and the office model.

The two halves of Map mode are written in different languages: the backend
(``web_chat/map_api.py``) makes the answer, the frontend (``scene.js`` +
``office_model.js``) draws it. Each half has its own tests; nothing yet proves
that the fields the backend promises - ``last_step``, ``subagents``,
``active_agents``, and the files' ``available``/``source``/``note`` - actually
survive the trip into the office the browser builds.

This test builds a *real* map payload by calling the very functions the route
calls (``map_api._chats`` and ``map_api._files``) on a real folder layout, hands
the JSON to a tiny Node probe that runs the real ``createScene`` and
``createOfficeModel``, and checks the promised facts came out the other side.
It is skipped when no Node runtime is installed, like the other optional
runtime test of this folder.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from web_chat import map_api

node = shutil.which("node")
pytestmark = pytest.mark.skipif(node is None, reason="a Node runtime is required")

ROOT = Path(__file__).resolve().parents[1]
PROBE = Path(__file__).resolve().parent / "js" / "office_payload_probe.mjs"


# -- a space just real enough for _chats and _files --------------------------------


class _Manager:
    def __init__(self, views):
        self._views = views

    def conversation_views(self):
        return list(self._views)

    def get_context_messages(self, context_id, *, limit=None, **kwargs):
        return {"context_id": context_id, "count": 0, "messages": []}


class _Turns:
    """A board with one running chat and its live turn."""

    def __init__(self, turn):
        self._turn = turn

    def is_running(self, chat_id):
        return True

    def get(self, chat_id):
        return (self._turn, None)


class _LiveTurn:
    """What ``_live_activity`` reads: the newest step and one delegated agent."""

    def recent_activity(self):
        return [
            {
                "id": "ctx-scout",
                "kind": "agent",
                "status": "running",
                "title": "Scout the modules",
                "at_ms": 5,
            },
            {
                "id": "step-1",
                "kind": "tool",
                "status": "running",
                "title": "Run the tests",
                "at_ms": 10,
                "duration_ms": 7,
                "summary": "SECRET narration must not leak",
            },
        ]

    def recent_steps(self):
        return []

    def plan_snapshot(self):
        return None


class Space:
    def __init__(self, root: Path):
        self.chat_spaces = True
        self.layout = SimpleNamespace(project_spaces=root / "projects")
        self.workspace_path = str(root / "workspace")
        self.turns = _Turns(_LiveTurn())
        self._views = []

    def context_manager(self):
        return _Manager(self._views)

    def awaiting_approval(self):
        return {}

    def chat_roots(self, chat_id):
        chat = self.layout.project_spaces.parent / "chat-spaces" / chat_id
        return SimpleNamespace(project_id="p", chat=chat) if chat_id == "chat-1" else None


def _payload(root: Path) -> dict:
    space = Space(root)
    # The project's own space exists but is empty; the work is in a chat's space.
    space.layout.project_spaces.joinpath("p").mkdir(parents=True)
    chat_space = space.layout.project_spaces.parent / "chat-spaces" / "chat-1"
    chat_space.mkdir(parents=True)
    (chat_space / "notes.md").write_text("work", encoding="utf-8")
    space._views.append(
        {
            "id": "chat-1",
            "metadata": {
                "project_id": "p",
                "title": "Builder desk",
                # What orchestrate leaves in the conversation's metadata: the
                # subagent's name and task, plus secrets the map must drop.
                "orchestrate_executors": {
                    "exec-1": {
                        "context_id": "ctx-builder",
                        "label": "Executor · prj-1",
                        "status": "running",
                        "bead_id": "prj-1",
                        "task": "Implement the office",
                        "instructions": "SECRET instructions",
                        "init_tools": ["SECRET tool"],
                    }
                },
            },
            "updated_at": "2026-01-02T00:00:00Z",
            "messages": [],
        }
    )
    chats = map_api._chats(space, "p")
    files = asyncio.run(
        map_api._files(space, "p", [item["chat_id"] for item in chats["items"]])
    )
    return {
        "project": {"id": "p", "title": "Office"},
        "path": [{"id": "p", "title": "Office"}],
        "tasks": {
            "available": False,
            "reason": "no tracker",
            "reason_code": "no_tracker",
            "items": [],
            "total": 0,
            "truncated": False,
        },
        "chats": chats,
        "files": files,
        "files_url": None,
    }


def test_the_map_payload_reaches_the_scene_and_the_office_model(tmp_path):
    payload = _payload(tmp_path)
    # No secret of the book or the narration leaves with the payload.
    dumped = json.dumps(payload)
    assert "SECRET" not in dumped

    payload_path = tmp_path / "map-payload.json"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    result = subprocess.run(
        [node, "--experimental-default-type=module", str(PROBE), str(payload_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    bridge = json.loads(result.stdout)

    # -- the chat's live action and its subagents survive the scene -----------
    item = bridge["chat_item"]
    assert item["last_step"]["title"] == "Run the tests"
    assert item["last_step"]["context_id"] == map_api.CONTEXT_ROOT_ID
    assert item["active_agents"] == 2
    by_context = {entry["context_id"]: entry for entry in item["subagents"]}
    assert by_context["ctx-builder"]["label"] == "Executor · prj-1"
    assert by_context["ctx-builder"]["status"] == "running"
    assert by_context["ctx-builder"]["task_id"] == "prj-1"
    assert by_context["ctx-builder"]["source"] == "executor"
    assert by_context["ctx-scout"]["label"] == "Scout the modules"
    assert by_context["ctx-scout"]["source"] == "trace"

    # -- the office draws them as helpers, with the action in the caption -----
    assert bridge["helper_count"] == 2
    assert "prj-1" in bridge["helper_task_ids"]
    # The backend's own provenance (executor book / trace) reaches the helpers.
    assert set(bridge["helper_sources"]) == {"executor", "trace"}
    assert "Run the tests" in bridge["chat_caption"]
    assert "2 subagents" in bridge["chat_caption"]

    # -- the files section says where the files came from, never "0 files" ----
    assert payload["files"]["available"] is True
    assert payload["files"]["source"] == map_api.SOURCE_CHAT
    assert payload["files"]["note"] == map_api.CHAT_FILES_NOTE
    assert bridge["map_files_available"] is True
    assert bridge["map_files_source"] == map_api.SOURCE_CHAT
    assert bridge["files_count"] == 1
    assert "FILES · 1" in bridge["file_zone_title"]
    assert map_api.CHAT_FILES_NOTE in bridge["file_zone_note"]
