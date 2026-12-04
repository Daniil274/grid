"""The public portal of a shared project: its page, its guests, its files, its chats.

These tests mount the two halves of :mod:`web_chat.project_share_api` the way
``web_chat.server`` does - the owner's routes under an ``identified`` space
dependency, the public ones on the app itself - over a space that is a few
plain objects: a conversations manager, a project store, and a data directory
outside ``/user``. The store, the sanitizer and the media engine are the real
ones, so what is checked here is the wiring: who may do what, that a link never
reaches the owner's personal space, that a byte range of a project's video is
answered while no lease is held, and that a large uploader is reachable through
a guest's cookie.
"""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from schemas.schemas import ContextMessage, UploadsPolicy
from tests.conftest import link
from tests.test_web_media_range import build_movie
from web_chat.project_share_api import (
    GUEST_COOKIE,
    MAX_SHARE_FILE_MB,
    MAX_SHARE_QUOTA_MB,
    register_project_share_routes,
)
from web_chat.project_shares import (
    CONTRIBUTOR,
    VIEWER,
    ProjectShareStore,
    resolve_project_space_root,
)
from web_chat.public_project import CSP as PAGE_CSP

MB = 1024 * 1024
USER = "u1"


# --------------------------------------------------------------------------- #
# A space made of plain objects
# --------------------------------------------------------------------------- #


def message(role, text, *, metadata=None, timestamp="2026-01-01T00:00:00+00:00"):
    return ContextMessage(role=role, content=text, timestamp=timestamp, metadata=dict(metadata or {}))


class Conversations:
    """The handful of ContextManager methods the portal uses."""

    def __init__(self):
        self.views = {}
        self.counter = 0

    def add(self, context_id, *, project_id, title, messages=()):
        self.views[context_id] = {
            "id": context_id,
            "messages": list(messages),
            "metadata": {"project_id": project_id, "title": title},
            "updated_at": "2026-01-01T00:00:00+00:00",
        }

    def conversation_view(self, context_id):
        view = self.views.get(context_id)
        if view is None:
            return None
        return {
            "id": view["id"],
            "messages": list(view["messages"]),
            "metadata": dict(view["metadata"]),
            "updated_at": view["updated_at"],
        }

    def conversation_rows(self):
        return [{"id": cid, "metadata": dict(view["metadata"])} for cid, view in self.views.items()]

    def has_context(self, context_id):
        return context_id in self.views

    def start_new_context(self, context_id=None):
        self.counter += 1
        chosen = context_id or f"ctx-new-{self.counter}"
        self.views[chosen] = {
            "id": chosen,
            "messages": [],
            "metadata": {},
            "updated_at": "2026-01-02T00:00:00+00:00",
        }
        return chosen

    def update_context_metadata(self, context_id, updates, *, create=True):
        view = self.views.get(context_id)
        if view is None:
            if not create:
                return False
            view = self.views[context_id] = {
                "id": context_id,
                "messages": [],
                "metadata": {},
                "updated_at": "2026-01-02T00:00:00+00:00",
            }
        view["metadata"].update(updates)
        return True

    def append_message_to(self, context_id, role, content, metadata=None):
        view = self.views.get(context_id)
        if view is None:
            return False
        view["messages"].append(message(role, content, metadata=metadata))
        return True


class Projects:
    """A project store that knows a few titles."""

    def __init__(self, titles):
        self.titles = dict(titles)

    def get(self, project_id):
        if project_id not in self.titles:
            return None
        return SimpleNamespace(id=project_id, title=self.titles[project_id], parent_id=None)

    def exists(self, project_id):
        return project_id in self.titles

    def list(self):
        return [self.get(pid) for pid in self.titles]

    def delete(self, project_id):
        if project_id not in self.titles:
            raise KeyError(project_id)
        del self.titles[project_id]
        return None, []


class Space:
    """A single-user space: its data lives outside ``/user``."""

    def __init__(self, root, conversations, projects):
        self.user_id = USER
        self.layout = None
        self.conversations_path = Path(root) / "data" / "conversations.json"
        self.workspace_path = Path(root) / "user"
        self.conversations = conversations
        self.project_store = projects

    def context_manager(self):
        return self.conversations

    def conversations_by_project(self):
        grouped = {}
        for context_id, view in self.conversations.views.items():
            grouped.setdefault(view["metadata"].get("project_id"), []).append(context_id)
        return grouped

    def project_exists(self, project_id):
        return self.project_store.exists(project_id)


class Pool:
    """The pool the public routes borrow the owner's space from."""

    def __init__(self, space):
        self.space = space
        self.calls = []

    @asynccontextmanager
    async def use(self, user_id):
        self.calls.append(user_id)
        yield self.space


def build_portal(tmp_path):
    conversations = Conversations()
    conversations.add(
        "ctx-1",
        project_id="prj-1",
        title="Project Alpha",
        messages=[
            message("system", "The system prompt with a secret key sk-live"),
            message("user", "look at [/api/workspace/files/project/src/app.py](here)"),
            message("assistant", "done", metadata={"kind": "tool_result"}),
            message("assistant", "done: /api/workspace/files/project/src/app.py"),
            message("assistant", "my private /api/workspace/files/user/notes.md and /user/notes.md"),
            message("assistant", "Tool result of shell: exit 1"),
            message("user", "hello", metadata={"guest_name": "Alice"}),
        ],
    )
    conversations.add("ctx-other", project_id="prj-2", title="Project Beta", messages=[message("user", "written by someone else")])
    projects = Projects({"prj-1": "Project Alpha", "prj-2": "Project Beta"})
    space = Space(tmp_path, conversations, projects)
    shares = ProjectShareStore(tmp_path / "shares")
    pool = Pool(space)

    async def current_space():
        return space

    policy = UploadsPolicy(max_file_mb=64, max_files=3, quota_mb=500, chunk_size_mb=1)
    app = FastAPI()
    api = APIRouter()
    register_project_share_routes(app, api, current_space, shares, pool, lambda: policy)
    app.include_router(api)
    return SimpleNamespace(
        app=app,
        client=TestClient(app),
        shares=shares,
        space=space,
        pool=pool,
        conversations=conversations,
        projects=projects,
        root=Path(tmp_path),
    )


@pytest.fixture
def portal(tmp_path):
    return build_portal(tmp_path)


def publish(client, *, token="prj-1", mode=CONTRIBUTOR, uploads=True, chat=True, invite="INVITE-123", **extra):
    body = {
        "mode": mode,
        "allow_uploads": uploads,
        "allow_guest_chat": chat,
        "max_file_mb": 1024,
        "quota_mb": 10 * 1024,
        **extra,
    }
    if invite is not None:
        body["invite_code"] = invite
    answer = client.post(f"/api/projects/{token}/share", json=body)
    assert answer.status_code == 200, answer.text
    return answer.json()


def join(client, token, *, name="Alice", code="INVITE-123"):
    return client.post(
        f"/api/public/projects/{token}/join", json={"display_name": name, "invite_code": code}
    )


def project_root(portal, project_id="prj-1"):
    return resolve_project_space_root(portal.space, project_id)


# --------------------------------------------------------------------------- #
# The owner's link
# --------------------------------------------------------------------------- #


def test_an_owner_publishes_edits_rotates_and_revokes(portal):
    client = portal.client
    assert client.get("/api/projects/prj-1/share").json() == {"shared": False}

    created = publish(client, token="prj-1")
    token = created["token"]
    assert created["path"] == f"/p/{token}"
    assert created["mode"] == CONTRIBUTOR and created["invite_required"] is True

    state = client.get("/api/projects/prj-1/share").json()
    assert state["token"] == token and state["title"] == "Project Alpha"

    edited = client.post("/api/projects/prj-1/share", json={"title": "Project Alpha 2026"}).json()
    assert edited["token"] == token  # an edit never changes the address
    assert edited["title"] == "Project Alpha 2026"
    assert edited["mode"] == CONTRIBUTOR and edited["allow_uploads"] is True

    rotated = client.post("/api/projects/prj-1/share", json={"rotate": True}).json()
    assert rotated["token"] != token
    # The link handed out yesterday is dead the moment it is rotated.
    assert client.get(f"/p/{token}").status_code == 404
    assert client.get(f"/p/{rotated['token']}").status_code == 200

    removed = client.delete("/api/projects/prj-1/share").json()
    assert removed == {"shared": False, "removed": True}
    assert client.get(f"/p/{rotated['token']}").status_code == 404
    assert client.delete("/api/projects/prj-1/share").json()["removed"] is False


def test_an_owner_link_cannot_be_published_for_a_project_that_does_not_exist(portal):
    assert portal.client.post("/api/projects/prj-ghost/share", json={}).status_code == 404


def test_a_viewer_link_cannot_upload_or_host_guests(portal):
    refused = portal.client.post(
        "/api/projects/prj-1/share", json={"mode": VIEWER, "allow_uploads": True}
    )
    assert refused.status_code == 400
    assert "viewer" in refused.json()["detail"].lower()


def test_the_owner_limits_are_capped(portal):
    share = portal.client.post(
        "/api/projects/prj-1/share",
        json={"mode": CONTRIBUTOR, "allow_uploads": True, "max_file_mb": 999999, "quota_mb": 99999999},
    ).json()
    assert share["max_file_mb"] == MAX_SHARE_FILE_MB == 102400
    assert share["quota_mb"] == MAX_SHARE_QUOTA_MB == 10485760


# --------------------------------------------------------------------------- #
# The page
# --------------------------------------------------------------------------- #


def test_the_portal_page_carries_its_csp_and_its_shell(portal):
    token = publish(portal.client)["token"]
    page = portal.client.get(f"/p/{token}")
    assert page.status_code == 200
    assert page.headers["content-security-policy"] == PAGE_CSP
    assert page.headers["x-robots-tag"] == "noindex, nofollow"
    assert f'data-token="{token}"' in page.text
    assert "/static/js/project-share.js" in page.text
    assert "/static/styles/project-share.css" in page.text
    # The owner's text is escaped, never markup.
    portal.client.post("/api/projects/prj-1/share", json={"title": "<script>x</script>"})
    assert "<script>x</script>" not in portal.client.get(f"/p/{token}").text


def test_an_unknown_or_revoked_link_gets_the_missing_page(portal):
    missing = portal.client.get("/p/" + "z" * 40)
    assert missing.status_code == 404
    assert missing.headers["content-security-policy"] == PAGE_CSP
    assert "unavailable" in missing.text.lower()


# --------------------------------------------------------------------------- #
# Who may do what
# --------------------------------------------------------------------------- #


def test_metadata_lists_the_chats_and_says_what_a_stranger_may_do(portal):
    token = publish(portal.client)["token"]
    answer = portal.client.get(f"/api/public/projects/{token}")
    assert answer.status_code == 200
    meta = answer.json()
    assert meta["title"] == "Project Alpha" and meta["mode"] == CONTRIBUTOR
    assert meta["requires_invite"] is True
    assert meta["guest"] is None
    assert meta["can_upload"] is False and meta["can_chat"] is False
    assert meta["uploads_base"] == f"/api/public/projects/{token}/uploads/sessions"
    assert [chat["id"] for chat in meta["chats"]] == ["ctx-1"]
    assert meta["chats"][0]["title"] == "Project Alpha"


def test_a_guest_joins_with_the_code_and_is_known_by_cookie_and_by_token(portal):
    token = publish(portal.client)["token"]
    wrong = join(portal.client, token, code="wrong")
    assert wrong.status_code == 403

    accepted = join(portal.client, token, name="  Alice   Smith ")
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["guest"]["display_name"] == "Alice Smith"
    assert body["guest"]["guest_id"].startswith("gst-")
    assert body["guest_token"]
    assert GUEST_COOKIE in accepted.headers.get("set-cookie", "")
    assert body["can_upload"] is True and body["can_chat"] is True

    # The cookie the browser holds is enough on its own.
    meta = portal.client.get(f"/api/public/projects/{token}").json()
    assert meta["guest"]["display_name"] == "Alice Smith"
    assert meta["can_upload"] is True and meta["can_chat"] is True

    # And so is the bearer token, from a client that never saw the cookie.
    stranger = TestClient(portal.app)
    with_header = stranger.get(
        f"/api/public/projects/{token}", headers={"X-Grid-Guest-Token": body["guest_token"]}
    ).json()
    assert with_header["guest"]["guest_id"] == body["guest"]["guest_id"]
    with_bearer = stranger.get(
        f"/api/public/projects/{token}",
        headers={"Authorization": f"Bearer {body['guest_token']}"},
    ).json()
    assert with_bearer["guest"]["guest_id"] == body["guest"]["guest_id"]


def test_a_contributor_link_that_only_uploads_still_hosts_a_guest(portal):
    token = publish(portal.client, uploads=True, chat=False, invite=None)["token"]
    accepted = join(portal.client, token, code=None)
    assert accepted.status_code == 200, accepted.text
    rights = accepted.json()
    assert rights["can_upload"] is True and rights["can_chat"] is False
    # A guest with no chat rights cannot write into a discussion.
    written = portal.client.post(
        f"/api/public/projects/{token}/chats/ctx-1/messages", json={"content": "hey"}
    )
    assert written.status_code == 403


def test_a_viewer_link_hosts_no_guest_and_no_upload(portal):
    token = publish(portal.client, mode=VIEWER, uploads=False, chat=False)["token"]
    assert join(portal.client, token).status_code == 403
    assert portal.client.post(
        f"/api/public/projects/{token}/uploads/sessions",
        json={"filename": "a.bin", "size": 4},
    ).status_code == 403


# --------------------------------------------------------------------------- #
# Chats
# --------------------------------------------------------------------------- #


def test_a_project_chat_is_sanitized(portal):
    token = publish(portal.client)["token"]
    answer = portal.client.get(f"/api/public/projects/{token}/chats/ctx-1")
    assert answer.status_code == 200
    snapshot = answer.json()
    text = json.dumps(snapshot, ensure_ascii=False)
    assert "sk-live" not in text
    assert "Tool result of shell" not in text
    assert "/user" not in text
    assert f"/api/public/projects/{token}/files/src/app.py" in text
    guests = [entry for entry in snapshot["messages"] if entry.get("guest")]
    assert guests and guests[0]["author"] == "Alice"

    assert portal.client.get(f"/api/public/projects/{token}/chats/ctx-other").status_code == 404
    assert portal.client.get(f"/api/public/projects/{token}/chats/ghost").status_code == 404


def test_a_guest_writes_into_a_chat(portal):
    token = publish(portal.client)["token"]
    assert portal.client.post(
        f"/api/public/projects/{token}/chats/ctx-1/messages", json={"content": "without joining"}
    ).status_code == 403
    join(portal.client, token)
    posted = portal.client.post(
        f"/api/public/projects/{token}/chats/ctx-1/messages", json={"content": "we arrived"}
    )
    assert posted.status_code == 201, posted.text
    assert posted.json()["author"] == "Alice" and posted.json()["guest"] is True

    snapshot = portal.client.get(f"/api/public/projects/{token}/chats/ctx-1").json()
    assert snapshot["messages"][-1]["content"] == "we arrived"
    assert snapshot["messages"][-1]["author"] == "Alice"


def test_a_guest_opens_a_topic_and_it_becomes_a_project_chat(portal):
    token = publish(portal.client)["token"]
    join(portal.client, token)
    made = portal.client.post(
        f"/api/public/projects/{token}/chats", json={"title": "Day 1", "content": "we set off"}
    )
    assert made.status_code == 201, made.text
    chat_id = made.json()["id"]

    snapshot = portal.client.get(f"/api/public/projects/{token}/chats/{chat_id}").json()
    assert snapshot["title"] == "Day 1"
    assert snapshot["message_count"] == 1
    assert snapshot["messages"][0]["guest"] is True

    meta = portal.client.get(f"/api/public/projects/{token}").json()
    assert chat_id in {chat["id"] for chat in meta["chats"]}
    assert portal.conversations.views[chat_id]["metadata"]["project_id"] == "prj-1"


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #


def test_the_file_tree_hides_the_servers_own_directories(portal):
    token = publish(portal.client)["token"]
    root = project_root(portal)
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "notes.md").write_text("notes", encoding="utf-8")
    (root / ".grid-upload-sessions").mkdir()
    (root / ".grid-upload-sessions" / "x.part").write_bytes(b"junk")

    listing = portal.client.get(f"/api/public/projects/{token}/files").json()
    names = [entry["name"] for entry in listing["entries"]]
    assert names == ["docs"]

    sub = portal.client.get(f"/api/public/projects/{token}/files", params={"path": "docs"}).json()
    plan = sub["entries"][0]
    assert plan["kind"] == "file" and plan["size"] == len("notes".encode("utf-8"))
    assert plan["url"] == f"/api/public/projects/{token}/files/" + quote("docs/notes.md")

    assert portal.client.get(
        f"/api/public/projects/{token}/files", params={"path": "../user"}
    ).status_code == 404


def test_a_joined_guest_makes_a_folder(portal):
    token = publish(portal.client)["token"]
    assert portal.client.post(
        f"/api/public/projects/{token}/files/mkdir", json={"path": "reports/q1"}
    ).status_code == 403
    join(portal.client, token)
    made = portal.client.post(
        f"/api/public/projects/{token}/files/mkdir", json={"path": "reports/q1/drafts"}
    )
    assert made.status_code == 201, made.text
    assert (project_root(portal) / "reports/q1" / "drafts").is_dir()


def test_a_file_of_the_project_is_served_with_ranges_and_head(portal):
    token = publish(portal.client)["token"]
    data = bytes(index % 256 for index in range(4096))
    (project_root(portal) / "clip.bin").write_bytes(data)
    url = f"/api/public/projects/{token}/files/clip.bin"

    whole = portal.client.get(url)
    assert whole.status_code == 200 and whole.content == data
    assert whole.headers["accept-ranges"] == "bytes"
    assert whole.headers["etag"].startswith('"')

    part = portal.client.get(url, headers={"Range": "bytes=100-199"})
    assert part.status_code == 206
    assert part.content == data[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(data)}"

    assert portal.client.get(url, headers={"Range": "bytes=99999-"}).status_code == 416

    head = portal.client.head(url)
    assert head.status_code == 200
    assert head.headers["content-length"] == str(len(data))
    assert head.headers["x-robots-tag"] == "noindex, nofollow"

    assert portal.client.get(f"/api/public/projects/{token}/files/ghost.bin").status_code == 404


def test_a_link_to_the_owners_personal_space_is_not_followed(portal, tmp_path):
    token = publish(portal.client)["token"]
    personal = portal.root / "user" / "notes.md"
    personal.parent.mkdir(parents=True, exist_ok=True)
    personal.write_text("secret", encoding="utf-8")
    link(project_root(portal) / "notes.md", personal, directory=False)
    assert portal.client.get(f"/api/public/projects/{token}/files/notes.md").status_code == 404


def test_a_video_of_the_project_plays_inline_and_probes(portal):
    token = publish(portal.client)["token"]
    movie = build_movie()
    (project_root(portal) / "clip.mp4").write_bytes(movie["data"])
    url = f"/api/public/projects/{token}/files/clip.mp4"

    played = portal.client.get(url)
    assert played.status_code == 200
    assert played.headers["content-type"] == "video/mp4"
    assert played.headers["content-disposition"].startswith("inline")
    assert played.headers["content-security-policy"].startswith("default-src 'none'")

    probe = portal.client.get(f"/api/public/projects/{token}/media-probe/clip.mp4")
    assert probe.status_code == 200, probe.text
    probed = probe.json()
    assert probed["width"] == 1920 and probed["height"] == 1080
    assert round(probed["fps"], 2) == round(60000 / 1001, 2)
    assert probed["codec"].startswith("avc1.")

    (project_root(portal) / "notes.txt").write_text("no video", encoding="utf-8")
    assert portal.client.get(
        f"/api/public/projects/{token}/media-probe/notes.txt"
    ).status_code == 415


# --------------------------------------------------------------------------- #
# Resumable uploads
# --------------------------------------------------------------------------- #


def payload(size):
    return bytes((index * 13 + 7) % 251 for index in range(size))


def send_chunks(client, base, session, data):
    chunk = session["chunk_size"]
    for index in range(session["total_chunks"]):
        piece = data[index * chunk : (index + 1) * chunk]
        answer = client.put(f"{base}/{session['session_id']}/chunks/{index}", content=piece)
        assert answer.status_code == 200, answer.text


def test_a_guest_uploads_a_large_file_in_chunks_into_a_project_folder(portal):
    token = publish(portal.client)["token"]
    join(portal.client, token)
    base = f"/api/public/projects/{token}/uploads/sessions"
    data = payload(2 * MB + 1234)

    started = portal.client.post(
        base,
        json={
            "filename": "clip.mp4",
            "size": len(data),
            "fingerprint": "fp-clip",
            "dir": "reports/q1",
        },
    )
    assert started.status_code == 201, started.text
    session = started.json()
    assert session["chunk_size"] == MB and session["total_chunks"] == 3

    # The connection drops after the first chunk: the same file is opened again
    # by its fingerprint, from a client whose address never mattered.
    first = data[:MB]
    assert portal.client.put(
        f"{base}/{session['session_id']}/chunks/0", content=first
    ).status_code == 200
    resumed = portal.client.post(
        base,
        json={"filename": "clip.mp4", "size": len(data), "fingerprint": "fp-clip", "dir": "reports/q1"},
    ).json()
    assert resumed["session_id"] == session["session_id"]
    assert resumed["created"] is False and resumed["received_chunks"] == [0]

    for index in (1, 2):
        piece = data[index * MB : (index + 1) * MB]
        assert portal.client.put(
            f"{base}/{session['session_id']}/chunks/{index}", content=piece
        ).status_code == 200

    ping = portal.client.head(f"{base}/{session['session_id']}")
    assert ping.status_code == 200
    assert ping.headers["x-upload-total-chunks"] == "3"

    done = portal.client.post(f"{base}/{session['session_id']}/complete")
    assert done.status_code == 200, done.text
    saved = done.json()
    assert saved["path"] == "reports/q1/clip.mp4"
    assert (project_root(portal) / "reports/q1" / "clip.mp4").read_bytes() == data

    # The file is in the tree the portal shows, with its public URL.
    listing = portal.client.get(
        f"/api/public/projects/{token}/files", params={"path": "reports/q1"}
    ).json()
    assert [entry["name"] for entry in listing["entries"]] == ["clip.mp4"]
    assert listing["entries"][0]["url"] == f"/api/public/projects/{token}/files/" + quote(
        "reports/q1/clip.mp4"
    )


def test_the_uploader_needs_a_joined_guest_and_honours_the_link_limits(portal):
    token = publish(portal.client, max_file_mb=1, quota_mb=2)["token"]
    base = f"/api/public/projects/{token}/uploads/sessions"
    anonymous = portal.client.post(base, json={"filename": "a.bin", "size": 4, "fingerprint": "f"})
    assert anonymous.status_code == 403

    join(portal.client, token)
    too_large = portal.client.post(base, json={"filename": "a.bin", "size": 3 * MB, "fingerprint": "f"})
    assert too_large.status_code == 400
    assert "1 MB" in too_large.json()["detail"]

    # The link's quota counts what is already there and what is still in flight.
    first = portal.client.post(base, json={"filename": "one.bin", "size": MB, "fingerprint": "fp-1"})
    assert first.status_code == 201
    piece = first.json()
    assert portal.client.put(
        f"{base}/{piece['session_id']}/chunks/0", content=b"x" * MB
    ).status_code == 200
    assert portal.client.post(f"{base}/{piece['session_id']}/complete").status_code == 200
    in_flight = portal.client.post(base, json={"filename": "two.bin", "size": MB, "fingerprint": "fp-2"})
    assert in_flight.status_code == 201
    over_quota = portal.client.post(base, json={"filename": "three.bin", "size": MB, "fingerprint": "fp-3"})
    assert over_quota.status_code == 413


def test_an_upload_session_can_be_cancelled(portal):
    token = publish(portal.client)["token"]
    join(portal.client, token)
    base = f"/api/public/projects/{token}/uploads/sessions"
    session = portal.client.post(
        base, json={"filename": "draft.bin", "size": 2 * MB, "fingerprint": "fp-draft"}
    ).json()
    assert portal.client.get(f"{base}/{session['session_id']}").status_code == 200
    assert portal.client.delete(f"{base}/{session['session_id']}").status_code == 204
    assert portal.client.get(f"{base}/{session['session_id']}").status_code == 404


# --------------------------------------------------------------------------- #
# Deleting a project takes its link with it
# --------------------------------------------------------------------------- #


def test_deleting_a_project_revokes_its_link(portal):
    from web_chat.projects_api import register_project_routes

    token = publish(portal.client)["token"]

    async def current_space():
        return portal.space

    app = FastAPI()
    api = APIRouter()
    register_project_routes(api, current_space, portal.shares)
    app.include_router(api)
    client = TestClient(app)

    removed = client.delete("/api/projects/prj-1")
    assert removed.status_code == 200, removed.text
    assert portal.shares.find(USER, "prj-1") is None
    assert portal.client.get(f"/p/{token}").status_code == 404
